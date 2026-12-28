"""MiniMax 语音网关。音频仅在当前请求内处理，不保存原始录音。"""
from io import BytesIO
import os
import wave

import httpx
from fastapi import HTTPException


def validate_recording(audio: bytes) -> None:
    """只接受网页录制的单声道 PCM，防止伪造格式和过长录音。"""
    try:
        with wave.open(BytesIO(audio), "rb") as recording:
            frames = recording.getnframes()
            if (recording.getnchannels(), recording.getsampwidth(), recording.getframerate()) != (1, 2, 16000):
                raise ValueError
            if not 1 <= frames <= 65 * 16000 or len(recording.readframes(frames)) != frames * 2:
                raise ValueError
    except (ValueError, EOFError, wave.Error) as error:
        raise HTTPException(400, "录音无效，请重新录制。") from error


async def call_voice(endpoint: str, **options) -> dict:
    """订阅 Key 和独立语音 Key 都只在服务端使用。"""
    from evan_agent.usage import record
    feature = '语音识别' if endpoint == 'speech_to_text' else '语音朗读'
    key = os.getenv("MINIMAX_VOICE_API_KEY") or os.getenv("MINIMAX_API_KEY")
    if not key:
        raise HTTPException(503, "尚未配置 MiniMax 语音密钥。")
    try:
        async with httpx.AsyncClient(timeout=45) as client:
            response = await client.post("https://api.minimaxi.com/v1/" + endpoint,
                                         headers={"Authorization": "Bearer " + key}, **options)
            response.raise_for_status()
            result = response.json()
        if not isinstance(result, dict) or (result.get("base_resp") or {}).get("status_code", 0) or result.get("error"):
            raise ValueError
        measurement = (dict(characters=len(options['json']['text']),voice=options['json']['voice_setting']['voice_id']) if 'json' in options
                       else dict(seconds=round((len(options['files']['file'][1])-44)/32000,2)))
        record(feature,result.get("usage"),**measurement,model=(options.get("json") or options.get("data"))["model"])
        return result
    except (httpx.HTTPError, ValueError, TypeError) as error:
        record(feature,error=error,model=(options.get("json") or options.get("data"))["model"])
        raise HTTPException(502, "MiniMax 语音调用失败，请检查网络、语音权限和额度。") from error


async def transcribe(audio: bytes) -> str:
    validate_recording(audio)
    result = await call_voice("speech_to_text", data={"model": "asr-1.0", "response_format": "json"},
                              files={"file": ("recording.wav", audio, "audio/wav")})
    text = result.get("text")
    if not isinstance(text, str) or not text.strip():
        raise HTTPException(422, "没有识别到语音，请靠近麦克风再试。")
    return text.strip()


async def narrate(text: str) -> bytes:
    from evan_agent.model_settings import settings
    result = await call_voice("t2a_v2", json={
        "model": settings()["voice"], "text": text, "stream": False,
        "voice_setting": {"voice_id": os.getenv("MINIMAX_VOICE_ID") or "male-qn-qingse"},
        "audio_setting": {"format": "mp3", "sample_rate": 32000, "bitrate": 128000, "channel": 1},
    })
    try:
        audio = bytes.fromhex(result["data"]["audio"])
        if not audio:
            raise ValueError
        return audio
    except (ValueError, KeyError, TypeError) as error:
        raise HTTPException(502, "语音服务未返回有效音频。") from error
