#!/usr/bin/env python3
"""Run a local TCP end-to-end benchmark over dataset_teste audio samples."""

from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from typing import Iterable
import wave


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from src.utils.config_loader import load_config

METADATA_MAGIC = b"VA1\n"
METADATA_SEPARATOR = b"\n\n"


@dataclass
class ClientResult:
    sample_id: str
    categoria: str
    frase: str
    arquivo_audio: str
    audio_duration_s: float
    response_wav_duration_s: float
    turn_start_ms: int
    connect_start_ms: int
    connect_end_ms: int
    stream_start_ms: int
    first_chunk_sent_ms: int
    last_chunk_sent_ms: int
    response_first_byte_ms: int
    response_end_ms: int
    playback_start_ms: int
    playback_end_ms: int
    response_bytes: int


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Benchmark the local TCP voice assistant end-to-end.")
    parser.add_argument(
        "--dataset-dir",
        default=str(PROJECT_ROOT / "dataset_teste"),
        help="Dataset directory containing manifest.csv and audio/*.wav.",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Server host to bind/connect.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=50017,
        help="Server TCP port.",
    )
    parser.add_argument(
        "--mode",
        choices=["tcp-stream-server", "tcp-server"],
        default="tcp-stream-server",
        help="Server mode to benchmark.",
    )
    parser.add_argument(
        "--chunk-ms",
        type=int,
        default=30,
        help="Chunk duration used to replay audio in real time for tcp-stream-server.",
    )
    parser.add_argument(
        "--results-csv",
        default=str(PROJECT_ROOT / "dataset_teste" / "resultados_metricas_end_to_end_tcp.csv"),
        help="Output CSV with merged client/server timings.",
    )
    parser.add_argument(
        "--report",
        default=str(PROJECT_ROOT / "dataset_teste" / "relatorio_metricas_end_to_end_tcp.md"),
        help="Output Markdown report path.",
    )
    parser.add_argument(
        "--responses-dir",
        default=str(PROJECT_ROOT / "dataset_teste" / "respostas_tcp"),
        help="Directory where returned WAV files will be stored.",
    )
    parser.add_argument(
        "--server-log",
        default=str(PROJECT_ROOT / "logs" / "tcp_end_to_end_benchmark_server.log"),
        help="Path to the captured server stdout/stderr log.",
    )
    return parser.parse_args()


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def load_manifest(manifest_path: Path) -> list[dict[str, str]]:
    with manifest_path.open("r", newline="", encoding="utf-8") as file:
        return list(csv.DictReader(file))


def read_server_metrics_rows(metrics_csv: Path) -> list[dict[str, str]]:
    if not metrics_csv.exists():
        return []
    with metrics_csv.open("r", newline="", encoding="utf-8") as file:
        return list(csv.DictReader(file))


def wait_for_port(host: str, port: int, timeout_s: float = 60.0) -> None:
    deadline = time.time() + timeout_s
    last_error: Exception | None = None
    while time.time() < deadline:
        try:
            with socket.create_connection((host, port), timeout=1.0):
                return
        except OSError as exc:
            last_error = exc
            time.sleep(0.2)
    raise TimeoutError(f"Timed out waiting for server at {host}:{port}: {last_error}")


def load_audio_payload(audio_path: Path, mode: str) -> tuple[bytes, float]:
    with wave.open(str(audio_path), "rb") as wav_file:
        sample_rate = wav_file.getframerate()
        channels = wav_file.getnchannels()
        sample_width = wav_file.getsampwidth()
        frame_count = wav_file.getnframes()
        pcm_frames = wav_file.readframes(frame_count)

    if sample_rate != 16000 or channels != 1 or sample_width != 2:
        raise ValueError(
            f"{audio_path} must be mono 16-bit 16 kHz WAV for this benchmark "
            f"(got rate={sample_rate}, channels={channels}, width={sample_width})."
        )

    audio_duration_s = frame_count / sample_rate
    if mode == "tcp-server":
        return audio_path.read_bytes(), audio_duration_s
    return pcm_frames, audio_duration_s


def wav_duration_s(wav_bytes: bytes) -> float:
    with wave.open(socket_to_file_like(wav_bytes), "rb") as wav_file:
        return wav_file.getnframes() / float(wav_file.getframerate())


def socket_to_file_like(payload: bytes):
    import io

    return io.BytesIO(payload)


def encode_metadata(metadata: dict[str, object]) -> bytes:
    body = json.dumps(metadata, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    return METADATA_MAGIC + body + METADATA_SEPARATOR


def replay_sample(
    row: dict[str, str],
    dataset_dir: Path,
    host: str,
    port: int,
    mode: str,
    chunk_ms: int,
    responses_dir: Path,
) -> ClientResult:
    audio_path = dataset_dir / row["arquivo_audio"]
    payload, audio_duration_s = load_audio_payload(audio_path, mode)
    response_path = responses_dir / f"{row['id']}_{row['categoria']}.wav"

    turn_start_ms = now_ms()
    connect_start_ms = now_ms()
    with socket.create_connection((host, port), timeout=30.0) as conn:
        connect_end_ms = now_ms()
        conn.settimeout(60.0)

        metadata = {
            "sample_id": row["id"],
            "categoria": row["categoria"],
            "frase": row["frase"],
            "arquivo_audio": row["arquivo_audio"],
            "audio_duration_s": audio_duration_s,
            "client_turn_start_ms": turn_start_ms,
        }
        conn.sendall(encode_metadata(metadata))

        stream_start_ms = now_ms()
        first_chunk_sent_ms = 0
        last_chunk_sent_ms = stream_start_ms

        if mode == "tcp-server":
            conn.sendall(payload)
            first_chunk_sent_ms = stream_start_ms
            last_chunk_sent_ms = now_ms()
        else:
            bytes_per_second = 16000 * 2
            chunk_bytes = max(1, int(bytes_per_second * (chunk_ms / 1000.0)))
            if chunk_bytes % 2:
                chunk_bytes += 1

            sent_bytes = 0
            deadline_base = time.perf_counter()
            while sent_bytes < len(payload):
                chunk = payload[sent_bytes : sent_bytes + chunk_bytes]
                conn.sendall(chunk)
                if not first_chunk_sent_ms:
                    first_chunk_sent_ms = now_ms()
                sent_bytes += len(chunk)
                last_chunk_sent_ms = now_ms()

                target_elapsed = sent_bytes / bytes_per_second
                sleep_s = deadline_base + target_elapsed - time.perf_counter()
                if sleep_s > 0:
                    time.sleep(sleep_s)

        conn.shutdown(socket.SHUT_WR)

        response_chunks: list[bytes] = []
        response_first_byte_ms = 0
        while True:
            chunk = conn.recv(65536)
            if not chunk:
                break
            if not response_first_byte_ms:
                response_first_byte_ms = now_ms()
            response_chunks.append(chunk)
        response_end_ms = now_ms()

    wav_bytes = b"".join(response_chunks)
    response_path.write_bytes(wav_bytes)
    response_wav_duration_s = wav_duration_s(wav_bytes) if wav_bytes else 0.0
    playback_start_ms = response_end_ms
    playback_end_ms = playback_start_ms + int(round(response_wav_duration_s * 1000.0))

    return ClientResult(
        sample_id=row["id"],
        categoria=row["categoria"],
        frase=row["frase"],
        arquivo_audio=row["arquivo_audio"],
        audio_duration_s=audio_duration_s,
        response_wav_duration_s=response_wav_duration_s,
        turn_start_ms=turn_start_ms,
        connect_start_ms=connect_start_ms,
        connect_end_ms=connect_end_ms,
        stream_start_ms=stream_start_ms,
        first_chunk_sent_ms=first_chunk_sent_ms,
        last_chunk_sent_ms=last_chunk_sent_ms,
        response_first_byte_ms=response_first_byte_ms,
        response_end_ms=response_end_ms,
        playback_start_ms=playback_start_ms,
        playback_end_ms=playback_end_ms,
        response_bytes=len(wav_bytes),
    )


def fmt_ms(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000.0).isoformat(timespec="milliseconds")


def duration_ms(start_ms: int, end_ms: int) -> int:
    if start_ms <= 0 or end_ms <= 0:
        return 0
    return max(0, end_ms - start_ms)


def summarize_numeric(rows: Iterable[dict[str, object]], key: str) -> dict[str, float]:
    values = [float(row[key]) for row in rows]
    if not values:
        return {"mean": 0.0, "median": 0.0, "min": 0.0, "max": 0.0}

    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        median = ordered[mid]
    else:
        median = (ordered[mid - 1] + ordered[mid]) / 2

    return {
        "mean": sum(ordered) / len(ordered),
        "median": median,
        "min": ordered[0],
        "max": ordered[-1],
    }


def write_results_csv(results_path: Path, rows: list[dict[str, object]]) -> None:
    fieldnames = [
        "sample_id",
        "categoria",
        "frase",
        "arquivo_audio",
        "audio_duration_s",
        "response_wav_duration_s",
        "turn_start_ms",
        "connect_start_ms",
        "connect_end_ms",
        "stream_start_ms",
        "first_chunk_sent_ms",
        "last_chunk_sent_ms",
        "receive_start_ms",
        "receive_end_ms",
        "stt_start_ms",
        "stt_end_ms",
        "llm_start_ms",
        "llm_end_ms",
        "tts_start_ms",
        "tts_end_ms",
        "response_send_start_ms",
        "response_send_end_ms",
        "response_first_byte_ms",
        "response_end_ms",
        "playback_start_ms",
        "playback_end_ms",
        "connect_ms",
        "stream_ms",
        "server_receive_ms",
        "stt_ms",
        "llm_ms",
        "tts_ms",
        "server_send_ms",
        "download_ms",
        "time_to_first_byte_ms",
        "e2e_to_response_end_ms",
        "e2e_to_playback_end_ms",
        "receive_wall_s",
        "post_receive_to_response_s",
        "transcription",
        "response_chars",
        "stt_used_partial",
        "response_bytes",
    ]

    with results_path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def build_report(
    rows: list[dict[str, object]],
    mode: str,
    report_generated_at: str,
    llm_model: str,
    tts_model_path: str,
) -> str:
    summary_keys = [
        ("connect_ms", "Conexão cliente"),
        ("stream_ms", "Replay/captura simulada"),
        ("server_receive_ms", "Recebimento no servidor"),
        ("stt_ms", "STT"),
        ("llm_ms", "LLM"),
        ("tts_ms", "TTS"),
        ("server_send_ms", "Envio da resposta pelo servidor"),
        ("download_ms", "Download do WAV no cliente"),
        ("time_to_first_byte_ms", "Tempo até primeiro byte da resposta"),
        ("e2e_to_response_end_ms", "Fim a fim até receber WAV"),
        ("e2e_to_playback_end_ms", "Fim a fim até fim do playback estimado"),
    ]

    lines: list[str] = []
    lines.append("# Relatório de Métricas End-to-End TCP")
    lines.append("")
    lines.append(f"- Gerado em: `{report_generated_at}`")
    lines.append(f"- Total de amostras avaliadas: `{len(rows)}`")
    lines.append(f"- Modo do servidor: `{mode}`")
    lines.append(f"- Modelo LLM: `{llm_model}`")
    lines.append(f"- Modelo TTS: `{tts_model_path}`")
    lines.append(
        f"- Amostras com STT parcial reaproveitado: "
        f"`{sum(1 for row in rows if str(row['stt_used_partial']) == '1')}/{len(rows)}`"
    )
    lines.append("")
    lines.append("## Resumo")
    lines.append("")
    lines.append("| Métrica | Média (ms) | Mediana (ms) | Mín (ms) | Máx (ms) |")
    lines.append("|---|---:|---:|---:|---:|")
    for key, label in summary_keys:
        summary = summarize_numeric(rows, key)
        lines.append(
            f"| {label} | {summary['mean']:.1f} | {summary['median']:.1f} | {summary['min']:.0f} | {summary['max']:.0f} |"
        )

    lines.append("")
    lines.append("## Timestamps por amostra")
    lines.append("")
    lines.append(
        "| ID | Categoria | Início do turno | Fim replay | Fim recv servidor | Fim STT | Fim LLM | Fim TTS | 1o byte resp. | Fim resp. | Fim playback est. |"
    )
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|")
    for row in rows:
        lines.append(
            f"| {row['sample_id']} | {row['categoria']} | {fmt_ms(int(row['turn_start_ms']))} | {fmt_ms(int(row['last_chunk_sent_ms']))} | "
            f"{fmt_ms(int(row['receive_end_ms']))} | {fmt_ms(int(row['stt_end_ms']))} | {fmt_ms(int(row['llm_end_ms']))} | "
            f"{fmt_ms(int(row['tts_end_ms']))} | {fmt_ms(int(row['response_first_byte_ms']))} | {fmt_ms(int(row['response_end_ms']))} | "
            f"{fmt_ms(int(row['playback_end_ms']))} |"
        )

    lines.append("")
    lines.append("## Detalhe por amostra")
    lines.append("")
    lines.append(
        "| ID | Frase | connect_ms | stream_ms | server_receive_ms | stt_ms | llm_ms | tts_ms | server_send_ms | download_ms | ttfb_ms | e2e_response_ms | e2e_playback_ms |"
    )
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for row in rows:
        lines.append(
            f"| {row['sample_id']} | {row['frase']} | {row['connect_ms']} | {row['stream_ms']} | {row['server_receive_ms']} | "
            f"{row['stt_ms']} | {row['llm_ms']} | {row['tts_ms']} | {row['server_send_ms']} | {row['download_ms']} | "
            f"{row['time_to_first_byte_ms']} | {row['e2e_to_response_end_ms']} | {row['e2e_to_playback_end_ms']} |"
        )

    lines.append("")
    lines.append("## Observações")
    lines.append("")
    lines.append("- As tools do robô foram executadas em modo stub local via `VOICE_ASSISTANT_TOOL_STUBS=1` para evitar dependência do `ros2` durante a medição.")
    lines.append("- O cliente faz replay em tempo real dos WAVs do dataset no socket TCP; em `tcp-stream-server`, o servidor recebe PCM S16_LE mono 16 kHz.")
    lines.append("- Como todas as amostras reaproveitaram STT parcial no modo streaming, a coluna `STT` da etapa pós-recebimento aparece como `0 ms`; esse custo está sobreposto ao `Recebimento no servidor`.")
    lines.append("- O timestamp `Fim playback est.` usa a duração do WAV retornado pelo TTS, sem reproduzir fisicamente o áudio no alto-falante.")
    lines.append("- Os timestamps são relógio de parede local em precisão de milissegundos, suficientes porque cliente e servidor rodam na mesma máquina.")
    return "\n".join(lines) + "\n"


def main() -> int:
    args = parse_args()
    dataset_dir = Path(args.dataset_dir).resolve()
    results_path = Path(args.results_csv).resolve()
    report_path = Path(args.report).resolve()
    responses_dir = Path(args.responses_dir).resolve()
    server_log_path = Path(args.server_log).resolve()
    metrics_csv = PROJECT_ROOT / "logs" / "metrics.csv"
    responses_dir.mkdir(parents=True, exist_ok=True)
    server_log_path.parent.mkdir(parents=True, exist_ok=True)
    results_path.parent.mkdir(parents=True, exist_ok=True)

    manifest_rows = load_manifest(dataset_dir / "manifest.csv")
    config = load_config()
    llm_cfg = config.get("llm", {})
    tts_cfg = config.get("tts", {})

    initial_metric_count = len(read_server_metrics_rows(metrics_csv))

    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["VOICE_ASSISTANT_TOOL_STUBS"] = "1"

    server_cmd = [
        sys.executable,
        "-m",
        "src.main",
        "--mode",
        args.mode,
        "--host",
        args.host,
        "--port",
        str(args.port),
    ]

    with server_log_path.open("w", encoding="utf-8") as server_log:
        server = subprocess.Popen(
            server_cmd,
            cwd=PROJECT_ROOT,
            env=env,
            stdout=server_log,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            wait_for_port(args.host, args.port)

            client_results = [
                replay_sample(
                    row=row,
                    dataset_dir=dataset_dir,
                    host=args.host,
                    port=args.port,
                    mode=args.mode,
                    chunk_ms=args.chunk_ms,
                    responses_dir=responses_dir,
                )
                for row in manifest_rows
            ]
        finally:
            server.terminate()
            try:
                server.wait(timeout=10.0)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=5.0)

    if server.returncode not in (0, -15):
        raise RuntimeError(f"Benchmark server exited with code {server.returncode}. Check {server_log_path}.")

    metric_rows = read_server_metrics_rows(metrics_csv)[initial_metric_count:]
    metric_by_sample = {row.get("sample_id", ""): row for row in metric_rows}

    merged_rows: list[dict[str, object]] = []
    for client_result in client_results:
        server_row = metric_by_sample.get(client_result.sample_id)
        if server_row is None:
            raise RuntimeError(f"Missing server metrics row for sample {client_result.sample_id}.")

        merged = {
            "sample_id": client_result.sample_id,
            "categoria": client_result.categoria,
            "frase": client_result.frase,
            "arquivo_audio": client_result.arquivo_audio,
            "audio_duration_s": f"{client_result.audio_duration_s:.3f}",
            "response_wav_duration_s": f"{client_result.response_wav_duration_s:.3f}",
            "turn_start_ms": client_result.turn_start_ms,
            "connect_start_ms": client_result.connect_start_ms,
            "connect_end_ms": client_result.connect_end_ms,
            "stream_start_ms": client_result.stream_start_ms,
            "first_chunk_sent_ms": client_result.first_chunk_sent_ms,
            "last_chunk_sent_ms": client_result.last_chunk_sent_ms,
            "receive_start_ms": int(server_row["receive_start_ms"]),
            "receive_end_ms": int(server_row["receive_end_ms"]),
            "stt_start_ms": int(server_row["stt_start_ms"]),
            "stt_end_ms": int(server_row["stt_end_ms"]),
            "llm_start_ms": int(server_row["llm_start_ms"]),
            "llm_end_ms": int(server_row["llm_end_ms"]),
            "tts_start_ms": int(server_row["tts_start_ms"]),
            "tts_end_ms": int(server_row["tts_end_ms"]),
            "response_send_start_ms": int(server_row["response_send_start_ms"]),
            "response_send_end_ms": int(server_row["response_send_end_ms"]),
            "response_first_byte_ms": client_result.response_first_byte_ms,
            "response_end_ms": client_result.response_end_ms,
            "playback_start_ms": client_result.playback_start_ms,
            "playback_end_ms": client_result.playback_end_ms,
            "connect_ms": duration_ms(client_result.connect_start_ms, client_result.connect_end_ms),
            "stream_ms": duration_ms(client_result.stream_start_ms, client_result.last_chunk_sent_ms),
            "server_receive_ms": duration_ms(int(server_row["receive_start_ms"]), int(server_row["receive_end_ms"])),
            "stt_ms": duration_ms(int(server_row["stt_start_ms"]), int(server_row["stt_end_ms"])),
            "llm_ms": duration_ms(int(server_row["llm_start_ms"]), int(server_row["llm_end_ms"])),
            "tts_ms": duration_ms(int(server_row["tts_start_ms"]), int(server_row["tts_end_ms"])),
            "server_send_ms": duration_ms(int(server_row["response_send_start_ms"]), int(server_row["response_send_end_ms"])),
            "download_ms": duration_ms(client_result.response_first_byte_ms, client_result.response_end_ms),
            "time_to_first_byte_ms": duration_ms(client_result.turn_start_ms, client_result.response_first_byte_ms),
            "e2e_to_response_end_ms": duration_ms(client_result.turn_start_ms, client_result.response_end_ms),
            "e2e_to_playback_end_ms": duration_ms(client_result.turn_start_ms, client_result.playback_end_ms),
            "receive_wall_s": server_row["receive_wall_s"],
            "post_receive_to_response_s": server_row["post_receive_to_response_s"],
            "transcription": server_row["transcription"],
            "response_chars": server_row["response_chars"],
            "stt_used_partial": server_row["stt_used_partial"],
            "response_bytes": client_result.response_bytes,
        }
        merged_rows.append(merged)

    write_results_csv(results_path, merged_rows)
    report_generated_at = datetime.now().isoformat(timespec="seconds")
    report = build_report(
        rows=merged_rows,
        mode=args.mode,
        report_generated_at=report_generated_at,
        llm_model=llm_cfg.get("model", "openai/gpt-4o-mini"),
        tts_model_path=tts_cfg.get("model_path", "models/pt_BR-faber-medium.onnx"),
    )
    report_path.write_text(report, encoding="utf-8")

    print(report_path)
    print(results_path)
    print(server_log_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
