FROM debian:bookworm

RUN apt-get update && apt-get install -y ffmpeg && rm -rf /var/lib/apt/lists/*

WORKDIR /audio
VOLUME /audio

# -reconnect* keeps ffmpeg attached across brief Icecast/source drop-outs;
# if it does exit, the compose restart policy brings it back.
CMD exec ffmpeg -hide_banner -loglevel warning \
  -reconnect 1 -reconnect_streamed 1 -reconnect_on_network_error 1 -reconnect_delay_max 10 \
  -i http://icecast-stream:8000/live.mp3 \
  -ac 1 -ar 44100 \
  -f segment -segment_time 12 -reset_timestamps 1 \
  snippet_%09d.wav
