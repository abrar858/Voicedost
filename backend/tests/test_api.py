import pytest
from fastapi.testclient import TestClient

from app.core import config
from app.services import tts
from app.main import app

client = TestClient(app)
models_ready = config.KOKORO_MODEL.exists() and config.KOKORO_VOICES.exists()


def test_health():
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_api_is_kept_out_of_search_results():
    r = client.get("/robots.txt")
    assert r.status_code == 200
    assert "Disallow: /" in r.text
    assert client.get("/health").headers["X-Robots-Tag"] == "noindex, nofollow"


def test_voices_hide_engine_ids():
    r = client.get("/voices")
    assert r.status_code == 200
    ids = {v["id"] for v in r.json()}
    assert {"george", "emma", "michael", "hindi-female", "hindi-male"} <= ids
    assert all("kokoro_voice" not in v for v in r.json())


def test_split_lines():
    assert tts.split_lines("Hello there. How are you?\n\nFine!") == ["Hello there.", "How are you?", "Fine!"]
    assert tts.split_lines("नमस्ते। आप कैसे हैं?") == ["नमस्ते।", "आप कैसे हैं?"]
    assert tts.split_lines("   \n  ") == []


def test_rejects_unknown_voice():
    r = client.post("/tts", json={"text": "Hi", "voice": "nobody"})
    assert r.status_code == 404


def test_rejects_too_long_try():
    r = client.post("/try", json={"text": "a" * (config.TRY_MAX_CHARS + 1)})
    assert r.status_code == 413


def test_rejects_bad_speed():
    r = client.post("/tts", json={"text": "Hi", "speed": 5})
    assert r.status_code == 422


@pytest.mark.skipif(not models_ready, reason="voice models not downloaded")
@pytest.mark.parametrize("voice,fmt", [("george", "mp3"), ("hindi-female", "wav")])
def test_generates_audio(voice, fmt):
    text = "Hello and welcome." if voice == "george" else "नमस्ते दोस्तों।"
    r = client.post("/tts", json={"text": text, "voice": voice, "format": fmt})
    assert r.status_code == 200, r.text
    assert float(r.headers["X-Audio-Seconds"]) > 0.3
    assert len(r.content) > 1000
    if fmt == "wav":
        assert r.content[:4] == b"RIFF"


def test_plans_match_site():
    from app.core.plans import PLANS
    assert PLANS["free"].minutes_per_month == 60
    assert PLANS["starter"].minutes_per_month == 300
    assert PLANS["creator"].minutes_per_month == 1000


def test_usage_is_unlimited_while_accounts_off():
    import asyncio
    from app.services import usage
    asyncio.run(usage.check_minutes(None, 999))  # must not raise
    assert asyncio.run(usage.record_usage(None, 1, "george", 10)) is None


def test_try_rate_limit(monkeypatch):
    from app.core import config
    from app.services import ratelimit
    monkeypatch.setattr(config, "TRY_PER_HOUR", 2)
    ratelimit._hits.clear()
    for _ in range(2):
        client.post("/try", json={"text": "Hi", "voice": "nobody"}, headers={"x-forwarded-for": "9.9.9.9"})
    r = client.post("/try", json={"text": "Hi", "voice": "george"}, headers={"x-forwarded-for": "9.9.9.9"})
    assert r.status_code == 429
    ratelimit._hits.clear()


def test_accounts_on_requires_login(monkeypatch):
    from app.core import config
    monkeypatch.setattr(config, "ACCOUNTS_ON", True)
    monkeypatch.setattr(config, "OPEN_STUDIO", False)
    r = client.post("/tts", json={"text": "Hello", "voice": "george"})
    assert r.status_code == 401
    assert client.get("/me").status_code == 401


def test_accounts_counts_minutes(monkeypatch):
    from app.core import config
    from app.services import supabase
    monkeypatch.setattr(config, "ACCOUNTS_ON", True)
    calls = []

    async def fake_user(token):
        return {"id": "u1", "email": "a@b.c"} if token == "good" else None

    async def fake_rpc(token, name, **params):
        calls.append(name)
        if name == "account_summary":
            return [{"plan": "free", "plan_minutes": 10, "plan_left": 0.01, "topup_left": 0,
                     "minutes_left": 0.01, "period_end": "2026-12-01T00:00:00Z", "is_admin": False}]
        return 0

    monkeypatch.setattr(supabase, "user_from_token", fake_user)
    monkeypatch.setattr(supabase, "rpc", fake_rpc)
    h = {"Authorization": "Bearer good"}
    assert client.get("/me", headers=h).json()["plan"] == "free"
    r = client.post("/tts", json={"text": "Hello there. " * 40, "voice": "george"}, headers=h)
    assert r.status_code == 402


def test_open_studio_daily_minutes(monkeypatch):
    from app.core import config
    from app.services import ratelimit
    monkeypatch.setattr(config, "OPEN_STUDIO", True)
    monkeypatch.setattr(config, "OPEN_STUDIO_MINUTES_PER_DAY", 30)
    ratelimit._daily.clear()
    ip = "8.8.8.8"
    assert ratelimit.record_open_studio(ip, 29 * 60) == 1.0
    ratelimit.check_open_studio_limit(ip, 30)  # 30 s fits in the last minute
    import fastapi
    with pytest.raises(fastapi.HTTPException):
        ratelimit.check_open_studio_limit(ip, 5 * 60)
    ratelimit.record_open_studio(ip, 60)
    r = client.post("/tts", json={"text": "Hello", "voice": "george"}, headers={"x-forwarded-for": ip})
    assert r.status_code == 429
    ratelimit._daily.clear()


@pytest.mark.skipif(not models_ready, reason="voice model not downloaded")
def test_job_flow_with_subtitles():
    import time
    from app.services import ratelimit
    ratelimit._daily.clear()
    with TestClient(app) as c:  # keeps the event loop alive between requests
        _job_flow(c)


def _job_flow(client):
    import time
    r = client.post("/jobs", json={"text": "First line.\nSecond line here.", "voice": "emma"})
    assert r.status_code == 200, r.text
    job = r.json()
    assert job["total"] == 2
    for _ in range(120):
        s = client.get(f"/jobs/{job['id']}").json()
        if s["status"] in ("done", "error"):
            break
        time.sleep(0.25)
    assert s["status"] == "done", s
    assert s["done"] == 2 and s["seconds"] > 0
    audio = client.get(f"/jobs/{job['id']}/audio")
    assert audio.status_code == 200 and len(audio.content) > 1000
    srt = client.get(f"/jobs/{job['id']}/srt").text
    assert "00:00:00,000 -->" in srt and "Second line here." in srt
    assert client.get("/jobs/nope").status_code == 404


def test_job_rejects_too_long():
    r = client.post("/jobs", json={"text": "a" * 10001, "voice": "emma"})
    assert r.status_code == 413


def test_urdu_script_uses_urdu_pronunciation():
    from app.core.voices import VOICES_BY_ID
    v = VOICES_BY_ID["hindi-female"]
    assert tts.lang_for("آج ہم ایک نئی کہانی سنیں گے۔", v) == "ur"
    assert tts.lang_for("नमस्ते दोस्तो", v) == "hi"
    assert tts.lang_for("Hello YouTube", VOICES_BY_ID["george"]) == "en-gb"
    assert tts.split_lines("پہلا جملہ۔دوسرا جملہ؟ Version 2.5 is out.") == ["پہلا جملہ۔", "دوسرا جملہ؟", "Version 2.5 is out."]


@pytest.mark.skipif(not models_ready, reason="voice model not downloaded")
def test_music_share_and_stats(tmp_path, monkeypatch):
    import time
    from app.core import config
    from app.services import ratelimit
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    ratelimit._daily.clear()
    assert len(client.get("/music").json()) == 6
    assert client.post("/jobs", json={"text": "Hi", "voice": "emma", "music": "nope"}).status_code == 404
    with TestClient(app) as c:
        job = c.post("/jobs", json={"text": "Music test line.", "voice": "grace", "music": "calm"}).json()
        for _ in range(120):
            s = c.get(f"/jobs/{job['id']}").json()
            if s["status"] in ("done", "error"):
                break
            time.sleep(0.25)
        assert s["status"] == "done", s
        assert s["seconds"] > 2.5  # lead-in + tail added
        srt = c.get(f"/jobs/{job['id']}/srt").text
        assert "00:00:00,800 -->" in srt  # cues shifted by the music lead-in
        share = c.post(f"/jobs/{job['id']}/share").json()
        assert c.post(f"/jobs/{job['id']}/share").json()["id"] == share["id"]
        meta = c.get(f"/shares/{share['id']}").json()
        assert meta["voice_name"] == "Grace" and meta["excerpt"] == "Music test line."
        audio = c.get(f"/shares/{share['id']}/audio")
        assert audio.status_code == 200 and len(audio.content) > 1000
        assert c.get("/shares/../../etc").status_code == 404
        assert c.get("/stats").json()["voiceovers"] >= 1


def test_script_reader_speakers_pauses_and_pronunciation():
    from app.core.voices import VOICES_BY_ID as V
    segs = tts.parse_script("Grace: Hi there. [pause 2s] Welcome.\nRyan: Thanks!\nNote: still Ryan.\n[pause 20s]",
                            V["george"], V, [("VoiceDost", "Voice Dost")])
    kinds = [(s.kind, s.voice.id if s.voice else None) for s in segs]
    assert kinds == [("speech", "grace"), ("pause", None), ("speech", "grace"),
                     ("speech", "ryan"), ("speech", "ryan"), ("pause", None)]
    assert segs[1].seconds == 2.0 and segs[-1].seconds == tts.MAX_PAUSE
    say = tts.parse_script("Try VoiceDost today, voicedost rocks.", V["george"], V, [("VoiceDost", "Voice Dost")])
    assert say[0].say == "Try Voice Dost today, Voice Dost rocks." and say[0].text.startswith("Try VoiceDost")


@pytest.mark.skipif(not models_ready, reason="voice model not downloaded")
def test_dialogue_job_subtitles_keep_original_text():
    import time
    from app.services import ratelimit
    ratelimit._daily.clear()
    with TestClient(app) as c:
        job = c.post("/jobs", json={"text": "Grace: Hello VoiceDost. [pause 1s]\nRyan: Hi!", "voice": "george",
                                    "pronunciations": [{"word": "VoiceDost", "say": "Voice Dost"}]}).json()
        assert job["total"] == 2
        for _ in range(120):
            s = c.get(f"/jobs/{job['id']}").json()
            if s["status"] in ("done", "error"):
                break
            time.sleep(0.25)
        assert s["status"] == "done", s
        srt = c.get(f"/jobs/{job['id']}/srt").text
        assert "Hello VoiceDost." in srt and "Hi!" in srt and "Ryan:" not in srt
