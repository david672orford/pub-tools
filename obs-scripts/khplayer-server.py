"""Embed the web server for KHPlayer in OBS so we can be sure it will be running"""

import os
import sys

scriptdir = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(scriptdir, ".libs"))
sys.path.insert(0, os.path.join(scriptdir, ".."))

from venv_tool import activate
activate()

import threading
import logging
import re
from typing import override

import obspython as obs
from werkzeug.serving import ThreadedWSGIServer

from obs_wrap import ObsScript, ObsWidget, ObsSettings
from app.utils.clean_logs import CleanlogWSGIRequestHandler
from app.utils.cache_maint import scan_cache
from app import create_app

# Disabled because we now do this in khplayer-logging.py
#logging.basicConfig(
#	level = logging.INFO,
#	format = "%(asctime)s %(levelname)s %(name)s %(message)s",
#	datefmt = "%H:%M:%S",
#	stream = sys.stdout,
#	)

class KHPlayer(ObsScript):
	"""
	<h2>KH Player—Server</h2>
	<p>KH Player loads videos and illustrations from JW.ORG. Enable it and point
	a browser or browser dock at
	<a href="http://127.0.0.1:5000/khplayer/">http://127.0.0.1:5000/khplayer/</a></p>
	"""

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)

		# Define script configuration GUI
		self.gui = [
			ObsWidget("text", "listen_address", "Listen Address", default_value="127.0.0.1"),
			ObsWidget("int", "listen_port", "Listen Port", default_value=5000, min=1024, max=65535, step=1),
			ObsWidget("bool", "enable", "Enable Server", default_value=False),
			ObsWidget("bool", "clean_cache", "Cache Expiration on Exit", default_value=True),
			ObsWidget("bool", "debug", "Debug", default_value=False),
			]

		# Instantiate the KH Player app and prepare to serve it.
		self.app = create_app()
		self.enable = False						# should the HTTP server be running?
		self.listen_address = "127.0.0.1"
		self.listen_port = 5000
		self.thread = None						# HTTP server thread
		self.server = None						# HTTP server object
		self.clean_cache = None
		self.logger = logging.getLogger("app")	# logger of the Flask app

		self.frontend_events.subscribe("theme-changed", lambda event: self.on_theme_changed())
		self.on_theme_changed()

	@override
	def on_gui_change(self, settings:ObsSettings) -> None:
		"""Accept settings from the script configuration GUI"""
		if settings.debug != self.debug:
			if settings.debug:
				self.logger.setLevel(logging.DEBUG)
				self.logger.debug("log_level set to DEBUG")
			else:
				self.logger.debug("log_level set to INFO")
				self.logger.setLevel(logging.INFO)
			self.debug = settings.debug

		if settings.enable != self.enable or settings.listen_address != self.listen_address or settings.listen_port != self.listen_port:
			self.logger.debug("enable changed from %s to %s", self.enable, settings.enable)
			self.enable = settings.enable
			self.listen_address = settings.listen_address
			self.listen_port = settings.listen_port
			self.apply_server_thread_state()

		self.clean_cache = settings.clean_cache

	@override
	def on_unload(self) -> None:
		"""OBS shutdown"""

		# Shut down the KH Player web server
		self.enable = False
		self.apply_server_thread_state()

		# Expire files from the media cache
		if self.clean_cache:
			with self.app.app_context():
				scan_cache(clean=True)

		self.logger.info("Shutdown complete")

	def on_theme_changed(self) -> None:
		theme = None
		config = obs.obs_frontend_get_user_config()
		if config:
			value = obs.config_get_string(config, "Appearance", "Theme")
			if type(value) is str:
				m = re.match(r"^com\.obsproject\.Yami\.(\w+)$", value)
				if m:
					theme = "yami-" + m.group(1).lower()
		if theme is None:
			if obs.obs_frontend_is_theme_dark():
				theme = "yami-default"
			else:
				theme = "yami-light"
		print(f"Theme is now {theme}")
		self.app.theme.set(theme)

	def apply_server_thread_state(self):
		"""Start or stop the HTTP server thread in accord with the current settings"""
		self.logger.debug("apply_server_thread_state(): enable=%s thread=%s", self.enable, self.thread)

		if self.thread is not None:
			self.logger.info("Stopping HTTP server...")
			self.server.shutdown()
			self.thread.join()
			self.thread = None
			self.server = None
			self.logger.info("HTTP server stopped.")

		if self.enable:
			self.logger.debug("Starting server...")
			try:
				self.server = MyThreadedWSGIServer(
					self.listen_address,
					self.listen_port,
					self.app,
					CleanlogWSGIRequestHandler,
					)
				self.thread = threading.Thread(target=self.server.serve_forever, name="khplayer-server")
				self.thread.daemon = True
				self.thread.start()
				self.logger.debug("Server is running.")
			except SystemExit:
				self.logger.error("Server failed to start.")

class MyThreadedWSGIServer(ThreadedWSGIServer):
	def process_request_thread(self, request, client_address):
		threading.current_thread().name = "khplayer-server"
		super().process_request_thread(request, client_address)

khplayer = KHPlayer(debug=False)
