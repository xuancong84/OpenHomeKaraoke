import os, sys, json, math, shutil, socket, subprocess, threading, time, logging, zipfile, signal, shlex, itertools
from lib.get_platform import *


def get_default_mpv_path(platform=None):
	p = shutil.which('mpv')
	if p:
		return p
	if platform == "windows":
		for q in [r"C:\Program Files\mpv\mpv.exe", r"C:\Program Files (x86)\mpv\mpv.exe"]:
			if os.path.isfile(q):
				return q
	elif platform == "osx":
		for q in ["/opt/homebrew/bin/mpv", "/usr/local/bin/mpv", "/Applications/mpv.app/Contents/MacOS/mpv"]:
			if os.path.isfile(q):
				return q
	return 'mpv'


class MPVClient:
	"""
	Player backend that drives an mpv process through its JSON IPC (--input-ipc-server).
	One mpv process is spawned per song (like VLCClient), but pitch shift, audio-track (vocal/nonvocal)
	switching, play speed, delays and subtitle visibility are all changed live, without restarting the process.

	Volume is exposed in VLC's scale (256 = 100%) so that Karaoke can treat both players identically.
	"""
	vol_increment = 10
	VOL_SCALE = 2.56  # VLC volume units per mpv volume percent

	def __init__(self, path = None, qrcode = None, url = None, extra_args = ''):
		self.platform = get_platform()
		self.path = path or get_default_mpv_path(self.platform)
		self.qrcode = qrcode
		self.url = url
		self.extra_args = shlex.split(extra_args or '')
		self.is_transposing = False  # kept for API compatibility with VLCClient, mpv never needs a restart to transpose
		self.process = None
		self.sock = None
		self.sock_path = None
		self._ids = itertools.count(1)
		self._pending = {}
		self._lock = threading.Lock()
		self._send_lock = threading.Lock()
		self._loaded = threading.Event()
		self._active = False		# a file is loaded/playing (False = mpv is idle)
		self._starting = False		# play_file() is in progress
		self._load_error = False
		self._wid = None
		self._gen = 0		# song counter, to cancel stale background work
		self._last_info = {}
		self._slave_aids = {}
		self._main_aid = None
		self._blend_on = False
		self._audio_src = None
		self._overlay_file = None

		if self.platform == "windows":
			self.tmp_dir = os.path.expanduser(r"~\\AppData\\Local\\Temp\\pikaraoke\\")
		else:
			self.tmp_dir = "/tmp/pikaraoke/"
		os.makedirs(self.tmp_dir, exist_ok = True)

		self.can_transpose = self._has_filter('rubberband')

	# ---------------------------------------------------------------- helpers
	def _has_filter(self, name):
		try:
			out = subprocess.run([self.path, '--af=help'], capture_output = True, timeout = 10).stdout.decode('utf-8', 'ignore')
			return any(L.split()[:1] == [name] for L in out.splitlines())
		except Exception:
			return False

	def available(self):
		return bool(shutil.which(self.path) or os.path.isfile(self.path))

	def handle_zipped_cdg(self, file_path):
		extracted_dir = os.path.join(self.tmp_dir, "extracted")
		if os.path.exists(extracted_dir):
			shutil.rmtree(extracted_dir)
		with zipfile.ZipFile(file_path, 'r') as z:
			z.extractall(extracted_dir)
		files = os.listdir(extracted_dir)
		mp3 = [f for f in files if f.lower().endswith('.mp3')]
		cdg = [f for f in files if f.lower().endswith('.cdg')]
		if not mp3 or not cdg:
			raise Exception("No .mp3 and .cdg pair was found in the zip file: " + file_path)
		return os.path.join(extracted_dir, mp3[0]), os.path.join(extracted_dir, cdg[0])

	# ------------------------------------------------------------------- IPC
	def _connect(self, timeout = 15):
		t0 = time.time()
		while time.time() - t0 < timeout:
			if self.process.poll() is not None:
				raise Exception("mpv exited prematurely")
			try:
				if self.platform == 'windows':
					self.sock = open(self.sock_path, 'r+b', buffering = 0)
				else:
					self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
					self.sock.connect(self.sock_path)
				threading.Thread(target = self._reader, args = (self.sock,), daemon = True).start()
				return
			except Exception:
				time.sleep(0.02)
		raise Exception("Cannot connect to mpv IPC socket")

	def _reader(self, sock):
		buf = b''
		try:
			while True:
				data = sock.recv(65536) if hasattr(sock, 'recv') else sock.read(1)
				if not data:
					break
				buf += data
				while b'\n' in buf:
					line, buf = buf.split(b'\n', 1)
					try:
						msg = json.loads(line)
					except Exception:
						continue
					if 'request_id' in msg:
						with self._lock:
							slot = self._pending.get(msg['request_id'])
						if slot:
							slot[1] = msg
							slot[0].set()
					else:
						ev = msg.get('event')
						if ev == 'start-file':
							self._active = True
						elif ev == 'file-loaded':
							self._loaded.set()
						elif ev == 'end-file':
							self._active = False
							if msg.get('reason') == 'error':
								self._load_error = True
		except Exception:
			pass
		finally:
			self._active = False
			with self._lock:  # wake up all waiters
				for slot in self._pending.values():
					slot[0].set()

	def cmd(self, *args, timeout = 3):
		"""Send an mpv command, return its 'data' on success, raise on failure."""
		if self.sock is None or self.process is None or self.process.poll() is not None:
			raise Exception("mpv is not running")
		rid = next(self._ids)
		slot = [threading.Event(), None]
		with self._lock:
			self._pending[rid] = slot
		try:
			payload = (json.dumps({'command': list(args), 'request_id': rid}) + '\n').encode('utf-8')
			with self._send_lock:
				if hasattr(self.sock, 'sendall'):
					self.sock.sendall(payload)
				else:
					self.sock.write(payload)
			if not slot[0].wait(timeout) or slot[1] is None:
				raise Exception(f"mpv command timed out: {args}")
			if slot[1].get('error') != 'success':
				raise Exception(f"mpv command {args} failed: {slot[1].get('error')}")
			return slot[1].get('data')
		finally:
			with self._lock:
				self._pending.pop(rid, None)

	def get(self, prop, default = None):
		try:
			return self.cmd('get_property', prop)
		except Exception:
			return default

	def set(self, prop, val):
		try:
			self.cmd('set_property', prop, val)
			return True
		except Exception as e:
			logging.warning(f"mpv set {prop}={val} failed: {e}")
			return False

	# ---------------------------------------------------------------- process
	def kill(self):
		if self.process is not None and self.process.poll() is None:
			logging.debug("mpv is currently playing, killing ...")
			try:
				self.process.kill()
				self.process.wait(timeout = 1)
			except subprocess.TimeoutExpired:
				try: os.killpg(self.process.pid, signal.SIGKILL)
				except Exception: pass
		self.process = None
		self._active = False
		try:
			if self.sock is not None: self.sock.close()
		except Exception: pass
		self.sock = None
		if self.sock_path and self.platform != 'windows':
			try: os.remove(self.sock_path)
			except Exception: pass
		if self._overlay_file:
			try: os.remove(self._overlay_file)
			except Exception: pass
			self._overlay_file = None

	def is_running(self):
		# "running" means a song is loaded/playing; the mpv process itself stays alive (idle) between songs
		return self.process is not None and self.process.poll() is None and (self._starting or self._active)

	def _process_alive(self):
		return self.process is not None and self.process.poll() is None

	def _spawn(self, wid, volume, fullscreen):
		self.kill()
		self.sock_path = (r'\\.\pipe\pikaraoke-mpv' if self.platform == 'windows' else os.path.join(self.tmp_dir, f'mpv-{os.getpid()}.sock'))
		command = [
			self.path,
			f"--input-ipc-server={self.sock_path}",
			"--no-terminal", "--msg-level=all=warn",
			"--idle=yes",  # stay alive between songs, no window is shown while idle
			"--no-osc", "--osd-level=0", "--no-input-default-bindings", "--no-input-vo-keyboard", "--no-input-cursor",
			"--cursor-autohide=always", "--keep-open=no", "--force-seekable=yes",
			"--audio-pitch-correction=yes", "--volume-max=400", "--hr-seek=yes", "--ontop",
			f"--volume={self._to_mpv_vol(volume) if volume else 100}",
		]
		if wid is not None:
			command += [f"--wid={int(wid)}"]
			if self.platform not in ('windows', 'osx') and os.environ.get('WAYLAND_DISPLAY'):
				# On a Wayland desktop (pygame runs through Xwayland) mpv would pick its Wayland GPU context, which
				# ignores --wid and opens a separate window. Force X11 so the video goes into the pygame window.
				command += ["--gpu-context=x11egl"]
		elif fullscreen:
			command += ["--fullscreen"]
		command += self.extra_args
		logging.info("mpv command: %s" % command)
		self._active = False
		self.process = subprocess.Popen(command, stdin = subprocess.DEVNULL)
		self._wid = wid
		self._connect()

	def play_file(self, file_path, volume, opts = {}):
		"""
		opts: wid, fullscreen, slave, audio_delay, sub_delay, show_subtitle, speed, transpose, start, paused
		Returns a dict {volume, has_video, has_subtitle}
		The mpv process is reused across songs (loadfile); it is only (re)spawned if it is not alive
		or if the window to embed into has changed.
		"""
		self._starting = True
		self._gen += 1
		try:
			cdg = None
			if file_path.lower().endswith('.zip'):
				file_path, cdg = self.handle_zipped_cdg(file_path)
			elif os.path.isfile(os.path.splitext(file_path)[0] + '.cdg') and file_path.lower().endswith(('.mp3', '.wav', '.flac', '.m4a')):
				cdg = os.path.splitext(file_path)[0] + '.cdg'

			if not self._process_alive() or self.sock is None or opts.get('wid') != self._wid:
				self._spawn(opts.get('wid'), volume, opts.get('fullscreen', True))
			elif self._active:
				self.cmd('stop')

			# reset all per-song state left over from the previous song, then configure before the first sound
			self._slave_aids = {}
			self._last_info = {}
			self._main_aid = None
			self._loaded.clear()
			self._load_error = False
			self.cmd('af', 'set', '')
			self._blend_on = False
			self.set('lavfi-complex', '')
			for k, v in (('pause', True), ('aid', 'auto'), ('sid', 'auto'), ('speed', float(opts.get('speed') or 1)),
			             ('audio-delay', float(opts.get('audio_delay') or 0)), ('sub-delay', float(opts.get('sub_delay') or 0)),
			             ('start', str(opts['start']) if opts.get('start') else 'none')):
				self.set(k, v)
			if volume:
				self.set('volume', self._to_mpv_vol(volume))
			if opts.get('wid') is None:
				self.set('fullscreen', bool(opts.get('fullscreen', True)))
			try: self.cmd('overlay-remove', 0)
			except Exception: pass

			self.cmd('loadfile', cdg or file_path, 'replace')
			t0 = time.time()
			while not self._loaded.is_set():
				if self._load_error:
					raise Exception("mpv failed to load the file")
				if not self._process_alive():
					raise Exception("mpv exited while loading the file")
				if time.time() - t0 > 30:
					raise Exception("mpv timed out loading the file")
				self._loaded.wait(0.05)

			self._audio_src = file_path
			if cdg:  # karaoke mp3+cdg: the cdg is the video, the mp3 is the audio
				self._main_aid = self._add_audio(file_path)
			else:
				auds = [t for t in self.get('track-list', []) if t.get('type') == 'audio']
				self._main_aid = auds[0]['id'] if auds else None
			tracks = self.get('track-list', [])
			has_video = any(t.get('type') == 'video' and not t.get('albumart') for t in tracks)
			has_subtitle = any(t.get('type') == 'sub' for t in tracks)

			if 'blend' in opts:
				self.set_blend(opts['blend'])
			else:
				self.set_slave(opts.get('slave', ''))
			if opts.get('transpose'):
				self.set_transpose(opts['transpose'])
			if has_subtitle:
				self.set_subtitle_visible(opts.get('show_subtitle', True))
			if has_video and self.qrcode and self.url:
				threading.Thread(target = self._show_overlay, args = (self._gen,), daemon = True).start()
			if not opts.get('paused'):
				self.set('pause', False)
			os.K.has_video = has_video
			return {'volume': self.get_info()['volume'], 'has_video': has_video, 'has_subtitle': has_subtitle}
		except Exception as e:
			logging.error("Playing file failed: " + str(e))
			self.kill()
			raise
		finally:
			self._starting = False

	def _add_audio(self, path, select = True):
		"""Load an external audio file as a track (and select it), return its track id."""
		try:
			self.cmd('audio-add', path, 'select' if select else 'auto')
		except Exception as e:
			logging.error(f"Cannot add audio track {path}: {e}")
			return None
		for t in self.get('track-list', []):
			if t.get('type') == 'audio' and t.get('external') and t.get('external-filename') == path:
				return t['id']
		return None

	# ------------------------------------------------------- live adjustments
	def _to_mpv_vol(self, v):
		return max(0, min(200, float(v) / self.VOL_SCALE))

	def set_transpose(self, semitones):
		"""Pitch shift in semitones, live (no restart). Returns False if mpv has no rubberband filter."""
		semitones = float(semitones)
		if semitones == 0:
			return self._af('')
		if not self.can_transpose:
			logging.error("This mpv build has no 'rubberband' audio filter, cannot transpose")
			return False
		scale = 2 ** (semitones / 12.0)
		fast = "" if get_platform() == "raspberry_pi" else ":engine=finer"
		return self._af(f"@pk:rubberband=pitch-scale={scale:.6f}{fast}") or self._af(f"@pk:rubberband=pitch-scale={scale:.6f}")

	def _af(self, spec):
		try:
			self.cmd('af', 'set', spec)
			return True
		except Exception as e:
			logging.warning(f"mpv af set '{spec}' failed: {e}")
			return False

	def _track_aid(self, path):
		"""Track id of '' (the file's own audio) or of an external audio file (loaded on first use, without selecting it)."""
		if not path:
			return self._main_aid
		aid = self._slave_aids.get(path)
		if aid is None:
			aid = self._add_audio(path, select = False)
			if aid is not None:
				self._slave_aids[path] = aid
		return aid

	def _blend_aid(self, path):
		"""
		Track id to use inside a lavfi-complex graph. The file's own embedded audio must not be mixed with external
		tracks: mpv feeds it into the graph at a different (buffered-ahead) position, which sounds like a doubled beat.
		Loading the media file itself as an external audio track gives sample-exact alignment with the vocal/nonvocal files.
		"""
		return self._track_aid(path or self._audio_src)

	def _set_graph(self, graph):
		"""
		Set lavfi-complex mid-song. Every change to it (set, modify, clear) makes mpv deselect the subtitle track while
		the 'sid' property still reports it, so setting the same sid again is a no-op: toggle it off and back on.
		"""
		sid = self.get('sid', False)
		ok = self.set('lavfi-complex', graph)
		if sid not in (False, None, 'no'):
			self.set('sid', 'no')
			self.set('sid', sid)
		return ok

	def set_blend(self, parts):
		"""
		Play several audio tracks at once, live (no restart, no seek): parts = [(path, weight), ...] where path ''
		is the file's own audio. One part = a plain track switch. Weights are used as linear gains.
		"""
		parts = [(p, float(w)) for p, w in parts if w > 0]
		if len(parts) <= 1:
			if not (self._blend_on and parts):
				return self.set_slave(parts[0][0] if parts else '')
			# already in graph mode: stay in it and just mix a single track, which avoids the audible gap of
			# tearing the graph down and re-selecting an aid
			parts = [(parts[0][0], 1.0)]
		aids = [(self._blend_aid(p), w) for p, w in parts]
		if any(a is None for a, _ in aids):
			logging.warning("Cannot blend: an audio track is missing, falling back to the first track")
			return self.set_slave(parts[0][0])
		if len(aids) == 1:
			graph = f"[aid{aids[0][0]}]anull[ao]"
		else:
			graph = ';'.join(f"[aid{a}]volume={w:.6f}[b{i}]" for i, (a, w) in enumerate(aids))
			graph += ';' + ''.join(f"[b{i}]" for i in range(len(aids))) + f"amix=inputs={len(aids)}:normalize=0:duration=longest[ao]"
		ok = self._set_graph(graph)
		self._blend_on = bool(ok)
		return ok

	def set_slave(self, path):
		"""Switch the audio track live: '' = the file's own audio (mixed), otherwise an external audio file (vocal/nonvocal)."""
		if self._blend_on:
			self._set_graph('')
			self._blend_on = False
			# the track that fed the graph still counts as selected, so selecting it again would be ignored (silence)
			self.set('aid', 'no')
		if not path:
			return self._main_aid is not None and self.set('aid', self._main_aid)
		aid = self._slave_aids.get(path)
		if aid is None:
			aid = self._add_audio(path)
			if aid is None:
				return False
			self._slave_aids[path] = aid
		return self.set('aid', aid)

	def set_audio_delay(self, sec):
		return self.set('audio-delay', float(sec))

	def set_subtitle_delay(self, sec):
		return self.set('sub-delay', float(sec))

	def set_subtitle_visible(self, show):
		return self.set('sub-visibility', bool(show))

	def _show_overlay(self, gen):
		"""Best-effort QR code + URL overlay at the bottom-right (the VLC marquee/logo equivalent)."""
		try:
			import pygame
			for _ in range(100):  # wait up to 5s for the video output to be configured
				ow, oh = self.get('osd-width', 0), self.get('osd-height', 0)
				if (ow and oh) or gen != self._gen or not self.is_running():
					break
				time.sleep(0.05)
			if not ow or not oh or gen != self._gen:
				return
			if not pygame.font.get_init():
				pygame.font.init()
			qr = pygame.transform.smoothscale(pygame.image.load(self.qrcode).convert_alpha() if pygame.display.get_surface() else pygame.image.load(self.qrcode).convert(32), (96, 96))
			font = pygame.font.Font(None, 24)
			lines = [font.render(t, True, (255, 255, 255)) for t in ("Pikaraoke - connect at:", self.url)]
			W = 96 + 16 + max(L.get_width() for L in lines) + 4
			H = 104
			surf = pygame.Surface((W, H), pygame.SRCALPHA)
			surf.fill((0, 0, 0, 160))
			surf.blit(qr, (4, 4))
			surf.blit(lines[0], (108, 30))
			surf.blit(lines[1], (108, 30 + lines[0].get_height() + 4))
			self._overlay_file = os.path.join(self.tmp_dir, f'mpv-overlay-{os.getpid()}.bgra')
			with open(self._overlay_file, 'wb') as f:
				f.write(pygame.image.tobytes(surf.premul_alpha(), 'BGRA'))
			self.cmd('overlay-add', 0, max(0, ow - W - 10), max(0, oh - H - 10), self._overlay_file, 0, 'bgra', W, H, W * 4)
		except Exception as e:
			logging.warning(f"Cannot show the QR overlay in mpv: {e}")

	# ------------------------------------------------ VLCClient-compatible API
	def get_info(self, refresh = False):
		if not self.is_running():
			return dict(self._last_info)
		try:
			t = self.get('time-pos')
			if t is None:
				return dict(self._last_info)
			length = self.get('duration') or 0
			info = {
				'time': round(t), 'length': round(length), 'position': (t / length) if length else 0,
				'volume': round(float(self.get('volume', 100)) * self.VOL_SCALE),
				'audiodelay': self.get('audio-delay', 0), 'subtitledelay': self.get('sub-delay', 0),
				'state': 'paused' if self.get('pause', False) else 'playing',
				'rate': self.get('speed', 1),
			}
			self._last_info = info
			return dict(info)
		except Exception:
			return dict(self._last_info)

	def pause(self, save_status = True):
		return self.set('pause', True)

	def play(self):
		return self.set('pause', False)

	def is_playing(self):
		return self.is_running() and self.get('pause', True) is False

	def is_paused(self):
		return self.is_running() and self.get('pause', False) is True

	def seek(self, seek_sec):
		s = str(seek_sec)
		try:
			self.cmd('seek', s, 'relative+exact' if s[:1] in '+-' else 'absolute+exact')
			return True
		except Exception as e:
			logging.warning(f"mpv seek failed: {e}")
			return False

	def restart(self):
		self.seek(0)
		return self.play()

	def stop(self):
		# stop the current song only; the idle mpv process is kept for the next song (kill() terminates it)
		try:
			self.cmd('stop', timeout = 1)
		except Exception:
			pass

	def vol_up(self):
		return self.set('volume', min(200, self.get('volume', 100) + self.vol_increment / self.VOL_SCALE))

	def vol_down(self):
		return self.set('volume', max(0, self.get('volume', 100) - self.vol_increment / self.VOL_SCALE))

	def vol_set(self, value):
		return self.set('volume', self._to_mpv_vol(value))

	def playspeed_set(self, value):
		return self.set('speed', max(0.01, min(100, float(value))))
