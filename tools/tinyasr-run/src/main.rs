//! Thin CLI runner around TelegramMessenger/TinyASR.
//!
//! Reads 16 kHz mono float32 little-endian PCM from a file or stdin and writes
//! a JSON transcript with word timestamps to stdout.
//!
//! Modes:
//!   tinyasr-run --detect --lid tinylid.bin --vad silero_vad.onnx --candidates fr,en --input audio.f32
//!   tinyasr-run --asr fr-de.tzf --vad silero_vad.onnx --lang fr --input audio.f32

use std::{env, fs, io::{self, Read, Write}, process};

fn usage() -> ! {
    eprintln!(
        "usage: tinyasr-run --asr MODEL.tzf --vad VAD.onnx --lang LANG [--beam N] [--threads N] [--para TPAR] [--input FILE]\n\
         \x20      tinyasr-run --detect --lid TINYLID.bin --vad VAD.onnx --candidates fr,en [--input FILE]"
    );
    process::exit(2);
}

fn arg_value(args: &[String], name: &str) -> Option<String> {
    args.iter().position(|a| a == name).and_then(|i| args.get(i + 1).cloned())
}

fn read_pcm(input: &Option<String>) -> Vec<f32> {
    let mut bytes = Vec::new();
    if let Some(path) = input {
        bytes = fs::read(path).unwrap_or_else(|e| {
            eprintln!("cannot read input {path}: {e}");
            process::exit(1);
        });
    } else if let Err(e) = io::stdin().read_to_end(&mut bytes) {
        eprintln!("cannot read stdin: {e}");
        process::exit(1);
    }
    if bytes.len() % 4 != 0 {
        eprintln!("input is not raw float32 PCM (size {} not divisible by 4)", bytes.len());
        process::exit(1);
    }
    bytes
        .chunks_exact(4)
        .map(|b| f32::from_le_bytes([b[0], b[1], b[2], b[3]]))
        .collect()
}

fn escape_json(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 2);
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out
}

fn write_word(out: &mut String, w: &tinyasr::Word) {
    out.push_str(&format!(
        "{{\"text\":\"{}\",\"start\":{:.4},\"end\":{:.4},\"join\":{}}}",
        escape_json(&w.text),
        w.start,
        w.end,
        w.join
    ));
}

fn join_words(words: &[tinyasr::Word]) -> String {
    let mut text = String::new();
    for (i, w) in words.iter().enumerate() {
        if i > 0 && !w.join {
            text.push(' ');
        }
        text.push_str(&w.text);
    }
    text.trim().to_string()
}

fn main() {
    let args: Vec<String> = env::args().collect();
    let detect = args.iter().any(|a| a == "--detect");
    let input = arg_value(&args, "--input");
    let vad_path = arg_value(&args, "--vad").unwrap_or_else(|| usage());
    let pcm = read_pcm(&input);

    if detect {
        let lid_path = arg_value(&args, "--lid").unwrap_or_else(|| usage());
        let candidates = arg_value(&args, "--candidates").unwrap_or_else(|| "fr,en".to_string());
        let allowed: Vec<&str> = candidates
            .split(',')
            .map(|s| s.trim())
            .filter(|s| !s.is_empty())
            .collect();
        let vad_bytes = fs::read(&vad_path).unwrap_or_else(|e| {
            eprintln!("cannot read vad {vad_path}: {e}");
            process::exit(1);
        });
        let mut lid = tinyasr::lid::Model::from_file(&lid_path).unwrap_or_else(|e| {
            eprintln!("cannot load tinylid: {e}");
            process::exit(1);
        });
        lid.set_vad(&vad_bytes).unwrap_or_else(|e| {
            eprintln!("cannot bind vad to tinylid: {e}");
            process::exit(1);
        });
        let (lang, p) = lid.detect(&pcm, &allowed).unwrap_or_else(|| {
            eprintln!("no speech detected");
            process::exit(1);
        });
        println!(
            "{{\"language\":\"{}\",\"p\":{:.4}}}",
            escape_json(&lang),
            p
        );
        return;
    }

    let asr_path = arg_value(&args, "--asr").unwrap_or_else(|| usage());
    let lang = arg_value(&args, "--lang").unwrap_or_else(|| usage());
    let beam: usize = arg_value(&args, "--beam")
        .and_then(|v| v.parse().ok())
        .unwrap_or(tinyasr::DEFAULT_BEAM);
    let threads: usize = arg_value(&args, "--threads")
        .and_then(|v| v.parse().ok())
        .unwrap_or(1);

    let mut models = tinyasr::Models::load_file(&asr_path, &vad_path).unwrap_or_else(|e| {
        eprintln!("cannot load models: {e}");
        process::exit(1);
    });
    if threads > 1 {
        models.set_threads(threads);
    }
    if let Some(para_path) = arg_value(&args, "--para") {
        models
            .set_para_file(Some(std::path::Path::new(&para_path)))
            .unwrap_or_else(|e| {
                eprintln!("cannot load tinypar: {e}");
                process::exit(1);
            });
    }

    let mut tr = tinyasr::Transcription::new(&models, &lang, beam).unwrap_or_else(|e| {
        eprintln!("cannot start transcription: {e}");
        process::exit(1);
    });
    for chunk in pcm.chunks(65536) {
        tr.push(chunk);
    }
    tr.finish();
    let actual_lang = tr.lang().to_string();
    let pieces: Vec<Vec<tinyasr::Word>> = tr.collect();

    let mut out = String::new();
    out.push_str(&format!("{{\"language\":\"{}\",\"segments\":[", escape_json(&actual_lang)));
    let mut first_seg = true;
    let mut flat_words: Vec<&tinyasr::Word> = Vec::new();
    let mut full_text_parts: Vec<String> = Vec::new();
    for piece in &pieces {
        let words: Vec<&tinyasr::Word> = piece.iter().filter(|w| !w.text.trim().is_empty()).collect();
        if words.is_empty() {
            continue;
        }
        flat_words.extend(words.iter().copied());
        let text = {
            let mut s = String::new();
            for (i, w) in words.iter().enumerate() {
                if i > 0 && !w.join {
                    s.push(' ');
                }
                s.push_str(&w.text);
            }
            s.trim().to_string()
        };
        if !text.is_empty() {
            full_text_parts.push(text.clone());
        }
        if !first_seg {
            out.push(',');
        }
        first_seg = false;
        let start = words.first().map(|w| w.start).unwrap_or(0.0);
        let end = words.last().map(|w| w.end).unwrap_or(start);
        out.push_str(&format!("{{\"start\":{:.4},\"end\":{:.4},\"text\":\"{}\",\"words\":[", start, end, escape_json(&text)));
        for (i, w) in words.iter().enumerate() {
            if i > 0 {
                out.push(',');
            }
            write_word(&mut out, w);
        }
        out.push_str("]}");
    }
    out.push_str("],\"words\":[");
    for (i, w) in flat_words.iter().enumerate() {
        if i > 0 {
            out.push(',');
        }
        write_word(&mut out, w);
    }
    out.push_str(&format!(
        "],\"text\":\"{}\"}}\n",
        escape_json(&full_text_parts.join(" "))
    ));

    let stdout = io::stdout();
    let mut handle = stdout.lock();
    if let Err(e) = handle.write_all(out.as_bytes()) {
        eprintln!("cannot write output: {e}");
        process::exit(1);
    }

    let _ = join_words; // keep helper available for future formatting tweaks
}
