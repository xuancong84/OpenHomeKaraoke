import os, json, time, logging, threading, subprocess, hashlib, shutil, itertools
from urllib.parse import quote

from lib.get_platform import get_platform

VIDEO_EXT = ('.mp4', '.m4v', '.webm', '.mov')	# containers that a browser <video> can play directly
AUDIO_EXT = ('.mp3', '.m4a', '.wav', '.flac', '.ogg', '.aac', '.opus')


class WebClient:
	"""
	Player backend that plays in a web browser (e.g. the browser of a smart TV that is not connected to this machine by
	an HDMI cable). It has the same API as MPVClient, but plays nothing itself: the TV opens the page '/tv', which keeps
	a websocket ('/ws_tv') to this object. Commands go to the TV as JSON, the TV reports time / paused / ended 4x per second.

	Like MPVClient, volume is exposed in VLC's scale (256 = 100%), and pitch/speed/tracks/delays change live.
	"""
	vol_increment = 10
	VOL_SCALE = 2.56
	is_transposing = False
	can_transpose = True
	is_web = True

	def __init__(self, download_path, audio_mode = 'quality'):
		self.download_path = download_path
		self.audio_mode = audio_mode	# 'quality' (decoded buffers, blending) or 'light' (single track, for weak TVs)
		self.tmp_dir = os.path.join('/tmp' if get_platform() != 'windows' else os.path.expanduser(r'~\\AppData\\Local\\Temp'), 'pikaraoke', 'web')
		os.makedirs(self.tmp_dir, exist_ok = True)
		self.conns = []
		self.lock = threading.Lock()
		self._ids = itertools.count(1)
		self._song = None		# the 'load' message of the current song, replayed to a TV that connects mid-song
		self._id = 0
		self._active = False
		self._paused = False
		self._time = 0.0
		self._seek_to, self._seek_until = 0.0, 0.0
		self._time_at = 0.0		# wall-clock time of the last report, to extrapolate between reports
		self._length = 0
		self._rate = 1.0
		self._volume = 256
		self._adelay = 0.0
		self._sdelay = 0.0
		self._semi = 0.0
		self._blend = []
		self._show_sub = True
		self._make_locks = {}
		self._info = {'up_next': None, 'next_user': None}	# shown on the idle screen of the TV
		self._stalled = False		# the TV is loading/buffering: the position does not advance
		self._make_lock = threading.Lock()

	# ------------------------------------------------------------ websocket to the TV(s)
	def handle_ws(self, ws):
		conn = {'ws': ws}
		with self.lock:
			self.conns.append(conn)
		logging.info("TV browser connected (%d connected)" % len(self.conns))
		try:
			if self._active and self._song:
				msg = dict(self._song)
				msg['start'] = self._position()
				msg['paused'] = self._paused
				self._send_one(conn, msg)
			else:
				self._send_one(conn, {'c': 'idle', 'mode': self.audio_mode, 'info': self._info})
			while ws.connected:
				data = ws.receive()
				if data is None:
					continue
				try:
					self._on_report(json.loads(data))
				except Exception as e:
					logging.warning("bad TV message %r: %s" % (data, e))
		finally:
			with self.lock:
				if conn in self.conns:
					self.conns.remove(conn)
			logging.info("TV browser disconnected (%d connected)" % len(self.conns))

	def _send_one(self, conn, msg):
		try:
			conn['ws'].send(json.dumps(msg))
			return True
		except Exception:
			with self.lock:
				if conn in self.conns:
					self.conns.remove(conn)
			return False

	def send(self, msg):
		with self.lock:
			conns = list(self.conns)
		for c in conns:
			self._send_one(c, msg)

	def push_info(self, up_next, next_user):
		"""Up next / next singer for the idle screen; pushed to the TVs only when it changes (so the TV never has to poll)."""
		info = {'up_next': up_next, 'next_user': next_user}
		if info != self._info:
			self._info = info
			self.send({'c': 'info', 'info': info})

	def has_tv(self):
		return bool(self.conns)

	def _on_report(self, m):
		if m.get('id') != self._id or not self._active:
			return		# stale report of a previous song
		t = m.get('t')
		if t == 'st':
			tm = float(m.get('time', 0))
			if time.time() < self._seek_until and abs(tm - self._seek_to) > 3:
				return		# sent before the TV got the seek: would put the position back
			self._time = tm
			self._time_at = time.time()
			if m.get('len'):
				self._length = float(m['len'])
			if 'paused' in m:
				self._paused = bool(m['paused'])
			self._stalled = bool(m.get('loading'))
		elif t == 'log':
			logging.warning("TV browser: %s" % m.get('msg'))
		elif t == 'dbg':
			logging.warning("TV video is %+.2fs off the audio (speed x%s, readyState %s, %s hard seeks, dropped %s/%s frames, %s) %s" % (
				m.get('d', 0), m.get('rate'), m.get('ready'), m.get('seeks'), m.get('dropped'), m.get('total'), m.get('size'), m.get('ua')))
		elif t == 'ended':
			self._active = False
		elif t == 'error':
			logging.error("TV browser cannot play this song: %s" % m.get('msg'))
			self._active = False

	def _position(self):
		if self._paused or self._stalled or not self._time_at:
			return self._time
		pos = self._time + (time.time() - self._time_at) * self._rate
		return min(pos, self._length) if self._length else pos

	# ------------------------------------------------------------ files served to the TV
	def rel(self, path):
		"""Path relative to the song directory (the key used in URLs)."""
		return os.path.relpath(path, self.download_path).replace(os.sep, '/')

	def abs(self, rel):
		"""Absolute path of a key, or None if it escapes the song directory."""
		base = os.path.abspath(self.download_path)		# lexical check only: song files may be symlinks to other directories
		p = os.path.normpath(os.path.join(base, rel))
		return p if p.startswith(base + os.sep) and os.path.isfile(p) else None

	@staticmethod
	def _probe(path):
		"""(has_video, has_subtitle, audio sample rate) via ffprobe; unknown values fall back to guesses from the extension."""
		ext = os.path.splitext(path)[1].lower()
		has_video, has_sub, sr = ext in VIDEO_EXT, False, 44100
		try:
			out = subprocess.check_output(['ffprobe', '-v', 'error', '-show_entries', 'stream=codec_type,codec_name,sample_rate:stream_disposition=attached_pic',
			                               '-of', 'json', path], stderr = subprocess.DEVNULL, timeout = 20)
			streams = json.loads(out).get('streams', [])
			has_video = any(s.get('codec_type') == 'video' and not s.get('disposition', {}).get('attached_pic') for s in streams)
			has_sub = any(s.get('codec_type') == 'subtitle' for s in streams)
			for s in streams:
				if s.get('codec_type') == 'audio' and s.get('sample_rate'):
					sr = int(s['sample_rate'])
					break
		except Exception as e:
			logging.warning("ffprobe failed for %s: %s" % (path, e))
		base = os.path.splitext(path)[0]
		has_sub = has_sub or any(os.path.isfile(base + e) for e in ('.srt', '.vtt', '.ass'))
		return has_video, has_sub, sr

	def _once(self, out, fn):
		"""Create the cache file 'out' with fn(tmp_path) exactly once, even if several requests ask for it at the same time."""
		if os.path.isfile(out):
			return out
		with self._make_lock:
			lock = self._make_locks.setdefault(out, threading.Lock())
		with lock:
			if not os.path.isfile(out):
				tmp = out + '.part' + os.path.splitext(out)[1]
				try:
					fn(tmp)
					os.replace(tmp, out)
				finally:
					if os.path.exists(tmp):
						os.remove(tmp)
		return out

	def _cache_name(self, path, tag, ext):
		st = os.stat(path)
		h = hashlib.md5(f"{path}|{st.st_size}|{st.st_mtime}|{tag}".encode()).hexdigest()
		return os.path.join(self.tmp_dir, h + ext)

	def audio_file(self, path, ratio = 1.0):
		"""
		A file the browser can play as audio for 'path' (a song file or a vocal/nonvocal track):
		ratio == 1: the file itself if it already is an audio file, else its audio stream copied out of the container;
		otherwise a WAV whose header sample rate is multiplied by ratio (= pitch shift by resampling). The TV then plays it
		at speed 1/ratio with the browser's own pitch-preserving time-stretch, which brings the tempo back.
		Returns (file path, effective ratio).
		"""
		ext = os.path.splitext(path)[1].lower()
		if abs(ratio - 1.0) < 1e-4:
			if ext in AUDIO_EXT:
				return path, 1.0
			out = self._cache_name(path, 'aud', '.m4a')
			def make(tmp):
				r = subprocess.run(['ffmpeg', '-y', '-v', 'error', '-i', path, '-vn', '-sn', '-c:a', 'copy', tmp])
				if r.returncode:
					subprocess.run(['ffmpeg', '-y', '-v', 'error', '-i', path, '-vn', '-sn', '-c:a', 'aac', '-b:a', '192k', tmp], check = True)
			return self._once(out, make), 1.0
		sr = self._probe(path)[2]
		new_sr = max(8000, min(192000, int(round(sr * ratio))))
		out = self._cache_name(path, f'pitch{new_sr}', '.wav')
		def make(tmp):
			subprocess.run(['ffmpeg', '-y', '-v', 'error', '-i', path, '-vn', '-sn', '-af', f'asetrate={new_sr}', '-ar', str(new_sr), '-f', 'wav', tmp], check = True)
		return self._once(out, make), new_sr / float(sr)

	def subtitle_file(self, path):
		"""WebVTT of the subtitles of a song (an external .srt/.vtt/.ass next to it, else its first embedded subtitle stream) or None."""
		base = os.path.splitext(path)[0]
		src = next((base + e for e in ('.vtt', '.srt', '.ass') if os.path.isfile(base + e)), None)
		out = self._cache_name(path, 'sub', '.vtt')
		def make(tmp):
			cmd = ['ffmpeg', '-y', '-v', 'error', '-i', src or path] + ([] if src else ['-map', '0:s:0']) + ['-f', 'webvtt', tmp]
			subprocess.run(cmd, check = True)
		try:
			return self._once(out, make)
		except Exception as e:
			logging.warning("no subtitles for %s: %s" % (path, e))
			return None

	# ------------------------------------------------------------ player API (same as MPVClient)
	def available(self):
		return True

	def is_running(self):
		return self._active

	def kill(self):
		self.stop()

	def _blend_msg(self, parts):
		out = []
		for p, w in parts:
			if w > 0:
				out.append([self.rel(p or self._file), float(w)])
		return out

	def play_file(self, file_path, volume, opts = {}):
		ext = os.path.splitext(file_path)[1].lower()
		if ext == '.zip' or (ext in AUDIO_EXT and os.path.isfile(os.path.splitext(file_path)[0] + '.cdg')):
			raise Exception("CDG karaoke is not supported by the web player")
		has_video, has_sub, sr = self._probe(file_path)
		self._file = file_path
		self._id = next(self._ids)
		self._rate = float(opts.get('speed') or 1)
		self._semi = float(opts.get('transpose') or 0)
		self._adelay = float(opts.get('audio_delay') or 0)
		self._sdelay = float(opts.get('sub_delay') or 0)
		self._show_sub = bool(opts.get('show_subtitle', True))
		if volume:
			self._volume = volume
		self._blend = self._blend_msg(opts['blend'] if 'blend' in opts else [(opts.get('slave', ''), 1.0)])
		self._time, self._time_at, self._length = float(opts.get('start') or 0), 0.0, 0
		self._paused = bool(opts.get('paused'))
		self._stalled = True
		key = self.rel(file_path)
		self._song = {
			'c': 'load', 'id': self._id, 'mode': self.audio_mode, 'file': key, 'title': os.path.basename(file_path),
			'video': ('/web/video?f=' + quote(key)) if has_video else None, 'has_video': has_video,
			'sub': ('/web/sub?f=' + quote(key)) if has_sub else None,
			'prefetch': [self.rel(p) for p in opts.get('prefetch', [])],
			'blend': self._blend, 'rate': self._rate, 'semi': self._semi, 'vol': self._volume,
			'adelay': self._adelay, 'sdelay': self._sdelay, 'show_sub': self._show_sub,
		}
		self._active = True
		msg = dict(self._song)
		msg['start'] = self._time
		msg['paused'] = self._paused
		self.send(msg)
		if not self.conns:
			logging.warning("No TV browser is connected: open /tv on the TV, the song starts playing there when it connects")
		return {'volume': self._volume, 'has_video': has_video, 'has_subtitle': has_sub}

	def _update(self, **kw):
		"""Remember a changed setting in the replayed load message and push it to the TV."""
		if self._song:
			self._song.update({k: v for k, v in kw.items() if k in self._song})
		kw['c'] = 'set'
		self.send(kw)
		return True

	def set_transpose(self, semitones):
		self._semi = float(semitones)
		return self._update(semi = self._semi)

	def set_blend(self, parts):
		self._blend = self._blend_msg(parts)
		return self._update(blend = self._blend)

	def set_slave(self, path):
		return self.set_blend([(path, 1.0)])

	def set_audio_delay(self, sec):
		self._adelay = float(sec)
		return self._update(adelay = self._adelay)

	def set_subtitle_delay(self, sec):
		self._sdelay = float(sec)
		return self._update(sdelay = self._sdelay)

	def set_subtitle_visible(self, show):
		self._show_sub = bool(show)
		return self._update(show_sub = self._show_sub)

	def set_audio_mode(self, mode):
		self.audio_mode = mode
		self.send({'c': 'mode', 'mode': mode})

	def get_info(self, refresh = False):
		return {
			'time': round(self._position()), 'length': round(self._length), 'position': (self._position() / self._length) if self._length else 0,
			'volume': round(self._volume), 'audiodelay': self._adelay, 'subtitledelay': self._sdelay,
			'state': 'paused' if self._paused else 'playing', 'rate': self._rate,
		}

	def pause(self, save_status = True):
		self._time = self._position()
		self._time_at = time.time()
		self._paused = True
		self.send({'c': 'pause'})
		return True

	def play(self):
		self._time_at = time.time()
		self._paused = False
		self.send({'c': 'play'})
		return True

	def is_playing(self):
		return self._active and not self._paused

	def is_paused(self):
		return self._active and self._paused

	def seek(self, seek_sec):
		s = str(seek_sec)
		pos = self._position() + float(s) if s[:1] in '+-' else float(s)
		pos = max(0.0, min(pos, self._length - 0.5) if self._length else pos)
		self._time, self._time_at = pos, time.time()
		self._seek_to, self._seek_until = pos, time.time() + 2.0
		self.send({'c': 'seek', 't': pos})
		return True

	def restart(self):
		self.seek(0)
		return self.play()

	def stop(self):
		if self._active:
			self._active = False
			self.send({'c': 'stop'})

	def _set_volume(self, v):
		self._volume = max(0, min(1024, float(v)))
		return self._update(vol = self._volume)

	def vol_up(self):
		return self._set_volume(self._volume + self.vol_increment)

	def vol_down(self):
		return self._set_volume(self._volume - self.vol_increment)

	def vol_set(self, value):
		return self._set_volume(value)

	def playspeed_set(self, value):
		self._time = self._position()
		self._time_at = time.time()
		self._rate = max(0.1, min(10.0, float(value)))
		return self._update(rate = self._rate)
