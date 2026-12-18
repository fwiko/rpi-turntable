settings.init.allow_root.set(true)

# Local control socket for the dashboard's input-gain slider. The port is
# published only on the Docker host's loopback interface by compose.yaml.
settings.server.telnet.set(true)
settings.server.telnet.bind_addr.set("0.0.0.0")
settings.server.telnet.port.set(1234)

# Software preamplifier before the MP3 encoder. The value is linear:
# 1.0 = 0 dB, 2.0 = +6 dB, 4.0 = +12 dB. Changes via telnet persist in /state.
gain = interactive.float("input_gain", float_of_string(getenv(default="1.0", "INPUT_GAIN")))
interactive.persistent("/state/interactive.json")

set("log.stdout", true)

stream =
  input.alsa(
    	device=getenv(default="plughw:0,0", "ALSA_DEVICE"),
	clock_safe=true
  )

stream = mksafe(stream)
stream = amplify(gain, stream)

output.icecast(
  %mp3(bitrate=128, samplerate=44100, stereo=true),
  host="icecast-stream",
  port=8000,
  password=getenv(default="hackme", "ICECAST_SOURCE_PASSWORD"),
  mount="live.mp3",
  public=true,
  icy_metadata="true",
  stream
)
