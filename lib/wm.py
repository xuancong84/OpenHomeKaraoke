import sys, ctypes, logging


def _find_sdl2():
	# pygame bundles its own libSDL2, find the one that is already loaded in this process
	try:
		for line in open('/proc/self/maps'):
			path = line.split()[-1] if line.split() else ''
			if 'libSDL2' in path and '.so' in path:
				return ctypes.CDLL(path)
	except Exception:
		pass
	return None


def get_native_window_id():
	"""
	Native window handle of the pygame window (X11 window id / Windows HWND), used to embed a video player into it.
	Returns None if it cannot be determined.

	Do NOT use pygame.display.get_wm_info() for this: on some builds (seen on aarch64 with pygame 2.5.2 and 2.6.1) it
	reads uninitialised memory and randomly segfaults the whole app (inside PyDict_SetItem). Here SDL is asked directly
	with a zero-initialised buffer instead.
	"""
	try:
		import pygame
		from pygame._sdl2.video import Window
		if sys.platform.startswith('linux'):
			sdl = _find_sdl2()
			if sdl is None:
				return None
			sdl.SDL_GetWindowFromID.restype = ctypes.c_void_p
			sdl.SDL_GetWindowFromID.argtypes = [ctypes.c_uint32]
			sdl.SDL_GetWindowWMInfo.restype = ctypes.c_int
			sdl.SDL_GetWindowWMInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
			sdl.SDL_GetVersion.argtypes = [ctypes.c_void_p]
			win = sdl.SDL_GetWindowFromID(Window.from_display_module().id)
			if not win:
				return None
			buf = (ctypes.c_ubyte * 2048)()		# zeroed, much larger than SDL_SysWMinfo
			sdl.SDL_GetVersion(ctypes.byref(buf))	# SDL_SysWMinfo starts with the SDL_version the caller was built for
			if not sdl.SDL_GetWindowWMInfo(win, ctypes.byref(buf)):
				return None
			subsystem = int.from_bytes(bytes(buf[4:8]), sys.byteorder)
			if subsystem == 2:		# SDL_SYSWM_X11: struct {Display *display; Window window;}
				return int.from_bytes(bytes(buf[16:24]), sys.byteorder)
			return None			# Wayland etc.: no embeddable id, the caller falls back to a standalone window
		return pygame.display.get_wm_info()['window']
	except Exception as e:
		logging.warning(f"Cannot get the native window id: {e}")
		return None
