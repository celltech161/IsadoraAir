source = input.alsa(buffer_size=1.0, device="airtap")
source = blank.detect(threshold=-40.0, max_blank=20.0, min_noise=0.5, source)

generation = "0123456789ab"
input_device_str = "airtap"
started_at = time()

dest_connected_1 = ref(null)
dest_since_1 = ref(null)
dest_connected_2 = ref(null)
dest_since_2 = ref(null)

last_status = ref("starting")
last_is_blank = ref(null)
audio_observed = ref(false)
since_ts = ref(time())
def write_state(status, is_blank, since) =
  file_ok = if file.exists("/run/isadoraair/liquidsoap_silence_airtap.json") then
    (try
      current_text = file.contents("/run/isadoraair/liquidsoap_silence_airtap.json")
      has_generation_key = string.contains(substring="\"generation\":", current_text)
      matches_ours = string.contains(substring="\"generation\":\"#{generation}\"", current_text)
        or string.contains(substring="\"generation\": \"#{generation}\"", current_text)
      matches_ours or (not has_generation_key)
    catch _ do
      true
    end : bool)
  else
    true
  end
  if file_ok then
    last_status.set(status)
    last_is_blank.set(is_blank)
    since_ts.set(since)
    destinations = [{id = "1", connected = dest_connected_1(), since = dest_since_1()}, {id = "2", connected = dest_connected_2(), since = dest_since_2()}]
    state = json.stringify(compact=true, {
      status = status,
      is_blank = is_blank,
      audio_observed = audio_observed(),
      input_device = input_device_str,
      pid = process.pid(),
      generation = generation,
      started_at = started_at,
      since = since,
      timestamp = time(),
      destinations = destinations,
    })
    file.write(data=state, atomic=true, temp_dir="/run/isadoraair", "/run/isadoraair/liquidsoap_silence_airtap.json")
  end
end

real_transition_seen = ref(false)
source.on_blank(synchronous=false, {
  real_transition_seen.set(true)
  write_state("silent", true, time())
})
source.on_noise(synchronous=false, {
  real_transition_seen.set(true)
  audio_observed.set(true)
  write_state("audio_ok", false, time())
})
write_state("starting", null, time())

classify_last_status = ref("")
classify_attempts = ref(0)
classify_last_frame_at = ref(0.0)
def classify_pending() =
  (not real_transition_seen()) and (classify_attempts() < 20 or classify_last_status() != "audio_ok")
end
source.on_frame(before=false, synchronous=true, {
  if classify_pending() then classify_last_frame_at.set(time()) end
})
def classify_startup() =
  if classify_pending() then
    if classify_attempts() < 20 then classify_attempts.set(classify_attempts() + 1) end
    frame_age = time() - classify_last_frame_at()
    levels = source.dB_levels()
    if frame_age >= 0.0 and frame_age <= 0.5 and source.is_ready() and levels != null then
      lv = null.get(levels)
      max_level = list.fold(fun (acc, x) -> if x > acc then x else acc end, -1000.0, lv)
      new_status = if max_level > -40.0 then "audio_ok" else "silent" end
      if list.length(lv) > 0 and new_status != classify_last_status() and
         (not real_transition_seen()) and (not source.is_blank()) then
        classify_last_status.set(new_status)
        if new_status == "audio_ok" then
          audio_observed.set(true)
          write_state("audio_ok", false, time())
        else
          write_state("silent", true, time())
        end
      end
    end
  end
end
thread.run(delay=1.0, every=0.5, classify_startup)

thread.run(every=60., {write_state(last_status(), last_is_blank(), since_ts())})

now_playing_delivered = ref("")
now_playing_condition = ref("")
now_playing_failures = ref(0)
def now_playing_read(np_path) =
  try
    content = file.contents(np_path)
    let json.parse (np : {title: string, artist: string, timestamp: string}) = content
    stamp = float_of_string(np.timestamp)
    if stamp >= 0. and stamp < infinity then
      (true, np.title, np.artist, np.timestamp)
    else
      (false, "", "", "")
    end
  catch _ do
    (false, "", "", "")
  end
end
def now_playing_note(condition, detail) =
  if condition != now_playing_condition() then
    now_playing_condition := condition
    print("now_playing: #{condition}#{detail}")
  end
end
def now_playing_snapshot() =
  let (ok, title, artist, stamp) = now_playing_read("/run/isadoraair/now_playing_v2.json")
  if ok then
    (true, false, title, artist, stamp)
  elsif not file.exists("/run/isadoraair/now_playing_v2.json") then
    let (legacy_ok, legacy_title, legacy_artist, legacy_stamp) = now_playing_read("/run/isadoraair/now_playing.json")
    if file.exists("/run/isadoraair/now_playing_v2.json") then
      let (current, title, artist, stamp) = now_playing_read("/run/isadoraair/now_playing_v2.json")
      (current, false, title, artist, stamp)
    else
      (legacy_ok, true, legacy_title, legacy_artist, legacy_stamp)
    end
  else
    (false, false, "", "", "")
  end
end
def poll_now_playing() =
  let (ok, use_compatibility, title, artist, stamp) = now_playing_snapshot()
  if ok then
    key = "#{stamp}\n#{title}\n#{artist}"
    if key != now_playing_delivered() then
      try
        source.insert_metadata(new_track=true, [("title", title), ("artist", artist), ("timestamp", stamp)])
        now_playing_delivered := key
        now_playing_failures := 0
        now_playing_note(if use_compatibility then "using the compatibility file" else "using the authoritative file" end, "")
      catch err do
        now_playing_failures := now_playing_failures() + 1
        now_playing_note("metadata insertion failed", " (#{err.kind})")
      end
    end
  else
    now_playing_failures := now_playing_failures() + 1
    now_playing_note("no valid snapshot; keeping the last metadata", "")
    if now_playing_failures() mod 300 == 0 then
      print("now_playing: still no valid snapshot after #{now_playing_failures()} polls")
    end
  end
  1.0
end
thread.run.recurrent(delay=0., fast=false, poll_now_playing)

post_diag_expected_frame_ms = frame.duration() * 1000.0
post_diag_last_frame_at = ref(0.0)
post_diag_frame_count = ref(0)
post_diag_frame_interval_ms = ref(0.0)
post_diag_arrival_jitter_count = ref(0)
post_diag_last_arrival_jitter_at = ref(0.0)
post_diag_last_arrival_jitter_late_ms = ref(0.0)
post_diag_max_arrival_jitter_ms = ref(0.0)
def observe_post_stereotool_frame(now) =
  previous_frame_at = post_diag_last_frame_at()
  frame_interval_ms = if previous_frame_at > 0.0 then
    (now - previous_frame_at) * 1000.0
  else
    0.0
  end
  post_diag_last_frame_at.set(now)
  post_diag_frame_count.set(post_diag_frame_count() + 1)
  post_diag_frame_interval_ms.set(frame_interval_ms)
  late_by_ms = frame_interval_ms - post_diag_expected_frame_ms
  if previous_frame_at > 0.0 and late_by_ms >= 8.0 then
    post_diag_arrival_jitter_count.set(post_diag_arrival_jitter_count() + 1)
    post_diag_last_arrival_jitter_at.set(now)
    post_diag_last_arrival_jitter_late_ms.set(late_by_ms)
    post_diag_max_arrival_jitter_ms.set(max(post_diag_max_arrival_jitter_ms(), late_by_ms))
  end
end
def observe_post_stereotool_frame_callback() =
  observe_post_stereotool_frame(time())
end
def write_post_stereotool_diag() =
  now = time()
  try
    state = json.stringify(compact=true, {
      timestamp = now,
      last_frame_at = post_diag_last_frame_at(),
      frame_interval_ms = post_diag_frame_interval_ms(),
      expected_frame_ms = post_diag_expected_frame_ms,
      frame_count = post_diag_frame_count(),
      arrival_jitter_count = post_diag_arrival_jitter_count(),
      last_arrival_jitter_at = post_diag_last_arrival_jitter_at(),
      last_arrival_jitter_late_ms = post_diag_last_arrival_jitter_late_ms(),
      max_arrival_jitter_ms = post_diag_max_arrival_jitter_ms(),
      source_time = float(post_diag_frame_count()) * frame.duration(),
      probe = 2,
      levels_db = source.dB_levels(),
      input_device = input_device_str,
      pid = process.pid(),
      generation = generation,
    })
    file.write(data=state, atomic=true, temp_dir="/run/isadoraair", "/run/isadoraair/post_stereotool_audio.json")
  catch _ do
    ()
  end
end
source.on_frame(before=false, synchronous=true, observe_post_stereotool_frame_callback)
thread.run(every=0.25, fast=false, write_post_stereotool_diag)

output_1 = output.shoutcast(%external(process="/usr/local/bin/fdkaac -R --raw-channels 2 --raw-rate 44100 --raw-format S16L -p 29 -b 64000 -f 2 -a 1 -S -o - -", header=false), host="127.0.0.1", port=1, password="secret", name="t", genre="t", url="http://example.invalid", public=false, format="audio/aacp", send_icy_metadata=true, icy_id=1, source)
def dest_connect_1() =
  dest_connected_1.set(true)
  dest_since_1.set(time())
  write_state(last_status(), last_is_blank(), since_ts())
end
def dest_disconnect_1() =
  dest_connected_1.set(false)
  dest_since_1.set(time())
  write_state(last_status(), last_is_blank(), since_ts())
end
output_1.on_connect(synchronous=false, dest_connect_1)
output_1.on_disconnect(synchronous=false, dest_disconnect_1)

output_2 = output.shoutcast(%mp3(bitrate=320), host="127.0.0.1", port=2, password="secret", name="t", genre="t", url="http://example.invalid", public=false, icy_id=2, source)
def dest_connect_2() =
  dest_connected_2.set(true)
  dest_since_2.set(time())
  write_state(last_status(), last_is_blank(), since_ts())
end
def dest_disconnect_2() =
  dest_connected_2.set(false)
  dest_since_2.set(time())
  write_state(last_status(), last_is_blank(), since_ts())
end
output_2.on_connect(synchronous=false, dest_connect_2)
output_2.on_disconnect(synchronous=false, dest_disconnect_2)
