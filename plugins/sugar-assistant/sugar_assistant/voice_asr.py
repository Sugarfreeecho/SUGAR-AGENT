"""通用本地语音转写模块（供微信、QQ、飞书兜底共用）。

将 `.wav` / `.opus` / `.ogg` / `.mp3` / `.amr` / `.m4a` / `.pcm` 解码为
16kHz 16-bit 单声道 WAV，交由宿主「语音输入与朗读」插件（POST /api/speech/transcribe）
完成识别，复用用户已配好的本地 SenseVoice 或 API 引擎。
"""
from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess
import urllib.error
import urllib.request
import uuid
from typing import Any

ASR_SAMPLE_RATE = 16000
ASR_BYTES_PER_SEC = ASR_SAMPLE_RATE * 2  # 16kHz * 16-bit mono
VOICE_PLUGIN_CHUNK_SEC = 58
ASR_MAX_CHUNKS = 5


def pcm16k_to_wav(pcm: bytes) -> bytes:
    """将 16kHz 16-bit 单声道 PCM 包装为标准 44 字节头 WAV。"""
    size = len(pcm)
    if size % 2 == 1:
        pcm = pcm + b"\x00"
        size += 1
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + size,
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        ASR_SAMPLE_RATE,
        ASR_BYTES_PER_SEC,
        2,
        16,
        b"data",
        size,
    )
    return header + pcm


def _find_ffmpeg() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        from .paths import PROJECT_ROOT

        tools_dir = os.path.join(PROJECT_ROOT, "tools")
        if os.path.isdir(tools_dir):
            exe_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
            for root, _dirs, files in os.walk(tools_dir):
                if exe_name in files:
                    return os.path.join(root, exe_name)
    except Exception:
        pass
    return ""


def audio_to_pcm16k(audio_path: str) -> bytes:
    """将音频文件解码为 16kHz 16-bit 单声道原始 PCM（优先 PyAV，兜底本机 ffmpeg）。"""
    if not audio_path or not os.path.isfile(audio_path):
        raise FileNotFoundError(f"语音文件不存在：{audio_path}")
    ext = os.path.splitext(audio_path)[1].lower()
    if ext == ".pcm":
        with open(audio_path, "rb") as fh:
            return fh.read()
    if ext == ".silk":
        raise RuntimeError("原始 SILK 语音尚未解码为 WAV（请确认 sidecar 已安装 silk-wasm）")

    av_err = ""
    try:
        import av  # type: ignore

        chunks: list[bytes] = []
        resampler = av.AudioResampler(format="s16", layout="mono", rate=ASR_SAMPLE_RATE)
        with av.open(audio_path) as container:
            stream = next((s for s in container.streams if s.type == "audio"), None)
            if stream is None:
                raise RuntimeError("文件中未包含音频轨道")
            for frame in container.decode(stream):
                for out_frame in resampler.resample(frame) or ():
                    chunks.append(bytes(out_frame.planes[0]))
            for out_frame in resampler.resample(None) or ():
                chunks.append(bytes(out_frame.planes[0]))
        pcm = b"".join(chunks)
        if pcm:
            return pcm
    except Exception as exc:
        av_err = str(exc)

    ffmpeg = _find_ffmpeg()
    if ffmpeg:
        proc = subprocess.run(
            [
                ffmpeg, "-hide_banner", "-loglevel", "error",
                "-i", audio_path,
                "-f", "s16le", "-acodec", "pcm_s16le", "-ac", "1", "-ar", str(ASR_SAMPLE_RATE),
                "pipe:1",
            ],
            capture_output=True,
            timeout=30,
        )
        if proc.returncode == 0 and proc.stdout:
            return proc.stdout
        ff_err = proc.stderr.decode("utf-8", "replace").strip()[:200]
        raise RuntimeError(f"ffmpeg 解码失败：{ff_err or f'exit {proc.returncode}'}")

    raise RuntimeError(f"无法解码语音文件（PyAV 失败：{av_err or '未安装'}，且未找到 ffmpeg）")


def transcribe_pcm_via_voice_plugin(
    pcm: bytes,
    *,
    prefix: str = "sugar",
    timeout: float = 60.0,
) -> dict[str, Any]:
    """调用宿主「语音输入与朗读」插件 POST /api/speech/transcribe。"""
    base = os.getenv("SUGAR_API_BASE", "http://127.0.0.1:8192").rstrip("/")
    chunk_bytes = VOICE_PLUGIN_CHUNK_SEC * ASR_BYTES_PER_SEC
    slices = [pcm[i : i + chunk_bytes] for i in range(0, len(pcm), chunk_bytes)][:ASR_MAX_CHUNKS]
    texts: list[str] = []
    for idx, part in enumerate(slices):
        wav_bytes = pcm16k_to_wav(part)
        req_id = f"{prefix}_{uuid.uuid4().hex[:12]}_{idx}"
        req = urllib.request.Request(
            f"{base}/api/speech/transcribe",
            data=wav_bytes,
            headers={
                "Content-Type": "audio/wav",
                "x-speech-request-id": req_id,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                err_obj = json.loads(raw)
                msg = str(err_obj.get("error") or err_obj.get("detail") or raw[:160])
                code = str(err_obj.get("code") or exc.code)
            except ValueError:
                msg = raw[:160] or str(exc)
                code = str(exc.code)
            return {"ok": False, "code": code, "error": f"语音输入插件不可用（{code}）：{msg}"}
        except Exception as exc:
            return {"ok": False, "error": f"连接语音输入插件失败：{exc}"}
        if not isinstance(data, dict) or not data.get("ok"):
            return {"ok": False, "error": str((data or {}).get("error") or "语音输入插件返回异常")}
        rec = str(data.get("text") or "").strip()
        if rec:
            texts.append(rec)
    return {
        "ok": True,
        "text": " ".join(texts).strip(),
        "chunks": len(slices),
        "via": "voice_input_plugin",
    }


def transcribe_local_voice(audio_path: str, *, channel: str = "im", timeout: float = 60.0) -> dict[str, Any]:
    """将本地语音文件解码并交由宿主语音输入插件转写。"""
    try:
        pcm = audio_to_pcm16k(audio_path)
    except Exception as exc:
        return {"ok": False, "error": f"音频解码失败：{exc}"}
    if not pcm:
        return {"ok": False, "error": "语音内容为空"}
    duration_sec = round(len(pcm) / ASR_BYTES_PER_SEC, 1)
    vp = transcribe_pcm_via_voice_plugin(pcm, prefix=channel, timeout=timeout)
    if not vp.get("ok"):
        return {**vp, "duration_sec": duration_sec}
    txt = str(vp.get("text") or "").strip()
    if not txt:
        return {"ok": False, "error": "未识别出有效语音文字", "duration_sec": duration_sec, "via": "voice_input_plugin"}
    return {
        "ok": True,
        "text": txt,
        "duration_sec": duration_sec,
        "chunks": int(vp.get("chunks") or 1),
        "via": "voice_input_plugin",
    }
