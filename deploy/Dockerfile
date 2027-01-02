# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
# Homespeak image: one container, three supervised processes (voice engine, core, screen engine).
# Stage 1 builds the sleep-sound .nsnd files (needs scipy/soundfile); stage 2 is the runtime.
FROM python:3.12-slim AS sounds
RUN apt-get update && apt-get install -y --no-install-recommends libsndfile1 && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir ".[sounds]"
COPY sounds.yaml ./
COPY sounds ./sounds
RUN voice-sounds build && voice-sounds info

FROM python:3.12-slim
# uid 10001 as the nightstand-voice image, so its data volume copies over with the same owner
RUN useradd --uid 10001 --create-home homespeak
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir ".[speakers]" && rm -rf src/*.egg-info build
# The speaker-recognition model (CAM++, Apache-2.0, 29.6 MB), checked against its pinned SHA-256. Loaded only once
# someone enrolls a voice (voice/speakers/model.py).
RUN homespeak speakers fetch-model --dir /app/models/speaker
# The wake check's keyword spotter (#81: k2-fsa's zipformer KWS, GigaSpeech, Apache-2.0, about 5 MB kept), each file
# checked against its pinned SHA-256 (voice/wakecheck.py).
RUN homespeak wake fetch-model --dir /app/models/wake
# The speech to text fallback (#34: NVIDIA's Parakeet TDT 0.6B v3, int8, CC-BY-4.0, 671 MB kept), each file checked
# against its pinned SHA-256 (voice/speech/local.py). Loaded only when Scribe fails: then about 620 MB resident.
RUN homespeak stt fetch-model --dir /app/models/stt
# The text to speech fallback (D154: Supertone's Supertonic 3, int8, OpenRAIL-M, 141 MB kept), each file checked
# against its pinned SHA-256 (voice/speech/local_tts.py). Loaded only when ElevenLabs fails: then about 260 MB.
# Its licence and use restrictions ship beside it and in /app/licenses (NOTICE).
RUN homespeak tts fetch-model --dir /app/models/tts
COPY licenses ./licenses
RUN cp licenses/Supertonic-3-OpenRAIL-M.txt /app/models/tts/LICENSE
COPY sounds.yaml NOTICE ./
COPY prompts ./prompts
COPY config.example ./config.example
# The text evals' cases and pretend house, for Run evals on the agent page (#2, D150); not the replay cache
COPY evals/cases ./evals/cases
COPY evals/ha ./evals/ha
COPY evals/house ./evals/house
COPY sounds/LICENSES.md ./sounds/LICENSES.md
COPY --from=sounds /src/build/sounds ./build/sounds
# The image's tag (sha-xxxxxxx, from CI), so a bug report says which build the server runs (voice/bugreport/)
ARG HOMESPEAK_BUILD=""
ENV HOMESPEAK_APP_DIR=/app HOMESPEAK_CONFIG=/config HOMESPEAK_DATA=/data HOMESPEAK_RUN=/tmp/homespeak \
    PYTHONUNBUFFERED=1 HOMESPEAK_BUILD=${HOMESPEAK_BUILD}
RUN mkdir /config /data && chown homespeak /config /data
USER homespeak
VOLUME /config /data
# 8765 voice ws:// and http:// (healthz, sounds), 8766 voice wss:// and https://, 8780 the web page (https)
EXPOSE 8765 8766 8780
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8765/healthz',timeout=4).status==200 else 1)"
CMD ["homespeak", "run"]
