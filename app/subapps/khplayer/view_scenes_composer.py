"""Scenes Tab, Composer"""

import importlib.util
from io import BytesIO
import json
import logging
import os
import sys
from threading import Thread
from time import sleep
from urllib.parse import unquote

from flask import current_app, request, render_template, redirect, Response, send_file

from .blueprint import blueprint
from ...utils.babel import gettext as _
from ...utils.background import flash, turbo, run_in_background
from .utils.controllers import obs, ObsError
from .utils.cameras import list_cameras
from .utils.zoom import zoom_tracker_loaded, find_second_window
from .utils.zoom_tracker import ZoomTracker

logger = logging.getLogger(__name__)

bounds_options = (
	(640, 720, 0, 0),		# Left half of screen
	#(640, 640, 0, 40),		# Left, square
	(640, 480, 0, 120),		# Left, 4:3
	(640, 360, 0, 180),		# Left, 16:9
	(320, 360, 0, 0),		# Portrait top-left
	(1280, 720, 0, 0),		# Fullscreen
	(320, 360, 960, 360),	# Portrait bottom-right
	(640, 360, 640, 180),	# Right, 16:9
	(640, 480, 640, 120),	# Right, 4:3
	#(640, 640, 640, 40),	# Right, square
	(640, 720, 640, 0),		# Right half of screen
	)

face_recognition_available = importlib.util.find_spec("face_recognition")

class SceneItem:
	def __init__(self, scene_item:dict):
		logger.debug("SceneItem: %s", scene_item)
		self.id = scene_item["sceneItemId"]
		self.index = scene_item["sceneItemIndex"]
		self.name = scene_item["sourceName"]
		self.enabled = scene_item["sceneItemEnabled"]
		self.source_uuid = scene_item["sourceUuid"]
		xform = scene_item["sceneItemTransform"]
		self.width = xform["sourceWidth"]
		self.height = xform["sourceHeight"]
		self.bounds_width = xform["boundsWidth"]
		self.bounds_height = xform["boundsHeight"]
		self.position_x = xform["positionX"]
		self.position_y = xform["positionY"]

		x_total_crop = xform["cropLeft"] + xform["cropRight"]
		y_total_crop = xform["cropTop"] + xform["cropBottom"]

		# The positions of our X and Y sliders
		self.x = (xform["cropLeft"] * 100.0 / x_total_crop) if x_total_crop >= 1.0 else 50
		self.y = (xform["cropBottom"] * 100.0 / y_total_crop) if y_total_crop >= 1.0 else 50

		self.zoom = self.height / float(self.height - y_total_crop)

		self.thumbnail_url = obs.get_source_screenshot(scene_item["sourceUuid"])

@blueprint.route("/scenes/composer/<scene_uuid>/")
def page_scenes_composer(scene_uuid:str):
	scene_name = None
	scene_items = []
	n_zoom_participants = 0

	try:
		scene_name = obs.get_scene_name(scene_uuid)

		for scene_item in obs.get_scene_item_list(scene_uuid=scene_uuid):

			# FIXME: An ffmpeg_source which is not playing will have zero width
			# so we skip it to avoid a ZeroDivisionError exception in SceneItem
			if scene_item["sceneItemTransform"]["sourceWidth"] == 0:
				continue

			# PTZ not appropriate for text or color sources
			if scene_item["inputKind"] is not None and scene_item["inputKind"].split("_")[0] in ("text", "color"):
				continue

			if scene_item["inputKind"] == "khplayer-zoom-participant":
				n_zoom_participants += 1

			# In order to do pseudo-PTZ we need to first make sure each item is scaled to bounds.
			xform = scene_item["sceneItemTransform"]
			if xform["boundsType"] == "OBS_BOUNDS_NONE":
				xform["boundsType"] = "OBS_BOUNDS_SCALE_INNER"
				xform["boundsWidth"] = 1280
				xform["boundsHeight"] = 720
				obs.set_scene_item_transform(scene_uuid, scene_item["sceneItemId"], xform)

			scene_items.append(SceneItem(scene_item))

	except ObsError as e:
		flash(_("OBS: %s") % str(e))

	return render_template("khplayer/scenes_composer.html",
		scene_uuid = scene_uuid,
		scene_name = scene_name,
		scene_items = sorted(scene_items, key=lambda scene_item: scene_item.position_x),
		cameras = list_cameras() if request.args.get("action") == "add-source" else None,
		remotes = current_app.config.get("VIDEO_REMOTES"),
		bounds_options = bounds_options,
		face_recognition_available = face_recognition_available,
		tracker = get_tracker() if (n_zoom_participants > 0) else None,
		top = "../../../",
		)

@blueprint.route("/scenes/composer/<scene_uuid>/action", methods=["POST"])
def page_scenes_composer_add_source(scene_uuid:str):
	try:
		action = request.form.get("action", "scene").split(":",1)
		match action[0]:

			case "rename-scene":
				obs.set_scene_name(scene_uuid, request.form["scene_name"])

			case "delete":
				obs.remove_scene_item(scene_uuid, int(request.form["scene_item_id"]))

			case "set-index":
				obs.set_scene_item_index(scene_uuid, int(request.form["scene_item_id"]), int(action[1]))

			case "add-camera":
				camera = request.form.get("camera")
				if camera is not None:
					obs.add_camera_source(scene_uuid, json.loads(unquote(camera)))

			case "add-zoom":
				if zoom_tracker_loaded():
					obs.add_existing_source(scene_uuid, f"Zoom Participant {action[1]}")
				elif action[1] == "0":
					capture_window = find_second_window()
					if capture_window is not None:
						scene_item_id = obs.add_capture_source(scene_uuid, capture_window)
						obs.scale_scene_item(scene_uuid, scene_item_id)

			case "add-remote":
				settings = current_app.config["VIDEO_REMOTES"][action[1]]
				obs.add_remote_source(scene_uuid, settings)

			case _:
				flash("Internal error: missing case: %s" % action[0])

	except ObsError as e:
		flash(_("OBS: %s") % str(e))

	sleep(1)
	return redirect(".")

@blueprint.route("/scenes/composer/<scene_uuid>/set-enabled", methods=["POST"])
def page_scenes_composer_enabled(scene_uuid:str):
	obs.set_scene_item_enabled(scene_uuid, request.json["id"], request.json["enabled"])
	return "OK"

@blueprint.route("/scenes/composer/<scene_uuid>/ptz", methods=["POST"])
def page_scenes_composer_ptz(scene_uuid:str):
	logger.debug("PTZ: %s", request.json)
	return ptz(scene_uuid=scene_uuid, **request.json)

def ptz(scene_uuid:str, sceneitem_id:int, bounds:str, new_bounds:bool, dimensions:str, x:int, y:int, zoom:float, face_source_uuid:str|None):
	bounds_width, bounds_height, position_x, position_y = map(float, bounds.split(" "))
	width, height = map(float, dimensions.split(" "))

	if face_source_uuid:
		face = find_face(face_source_uuid)
		if face:
			x, y, zoom = face

	# Where would we have to pad the image and by how much to match the aspect ratio of the bound?
	pad = Padded(width, height, bounds_width, bounds_height)

	# How many pixels must be cut off in each dimension?
	# If zoom is 1.0, the answer will be zero.
	normalized_zoom = zoom * (pad.padded_height / height)
	x_total_crop = max(0, pad.padded_width - (pad.padded_width / normalized_zoom) - pad.width_padding)
	y_total_crop = max(0, pad.padded_height - (pad.padded_height / normalized_zoom) - pad.height_padding)
	logger.debug("total crops: %s %s", x_total_crop, y_total_crop)

	# x and y specify the percent of the cut off pixels which should be
	# taken from the left and bottom sides respectively.
	crop_left = x_total_crop * (x / 100.0)
	crop_bottom = y_total_crop * (y / 100.0)

	xform = {
		"cropLeft": crop_left,
		"cropRight": (x_total_crop - crop_left),
		"cropTop": (y_total_crop - crop_bottom),
		"cropBottom": crop_bottom,
		}

	if new_bounds:
		xform.update({
			"boundsWidth": bounds_width,
			"boundsHeight": bounds_height,
			"positionX": position_x,
			"positionY": position_y,
			})

	obs.set_scene_item_transform(scene_uuid, sceneitem_id, xform)

	return {
		"x": x,
		"y": y,
		"zoom": zoom,
		}

# Figure out how well a width*height image would fit into a bounds_width*bounds_height space.
# Computed:
# width_padding -- Total width of black bars at top and bottom (0 if none)
# height_padding -- Total height of black bars at top and bottom (0 if none)
# padded_width -- Width after any black bars are added
# padded_height -- Height after any black bars are added
# All dimensions are in terms of image coordinate space units, not the bounds space.
class Padded:
	def __init__(self, width, height, bounds_width, bounds_height):

		# If we were to scale this image to the inner bounds (which in OBS
		# terminology means to make it as large as possible while preserving
		# the aspect ration and not cropping it at all) one side may have
		# black bars at top and bottom. Get the total thickness of the
		# top-bottom and left-right bars in the coordinate space of the image.
		height_fill_scale = bounds_height / height
		self.width_padding = max(0, (bounds_width - (width * height_fill_scale)) / height_fill_scale)

		width_fill_scale = bounds_width / width
		self.height_padding = max(0, (bounds_height - (height * width_fill_scale)) / width_fill_scale)

		logger.debug("fill scales: %s, %s", width_fill_scale, height_fill_scale)
		logger.debug("paddings: %s, %s", self.width_padding, self.height_padding)

		# Dimensions of image if it were padded to the same aspect ration as the bounds
		self.padded_width = width + self.width_padding
		self.padded_height = height + self.height_padding

#============================================================================
# Face Detection
# Takes a snapshot of the indicated scene, finds the face, and computes
# and returns a bust (head-and-shoulders) view box for the speaker.
# This uses:
#   https://pypi.org/project/face-recognition/
# The initial experimental code was more ambitious and may be of value later:
#   https://github.com/david672orford/pub-tools/blob/v0.8/app/subapps/khplayer/cli_obs.py
# The experimental code included:
#  * An alternative implementation using Batch-Face
#  * Attempts to infer a head-and-shoulders box from the face bbox
#  * Smooth panning and zooming of the OBS transform to the selected crop box
#============================================================================

def find_face(source_uuid:str):
	frame_width = 1280
	frame_height = 720
	bust_forehead_allowance = 0.7
	bust_breast_allowance = 1.0

	from face_recognition import load_image_file, face_locations

	# Take a screenshot from the camera
	tempfile = os.path.join(current_app.instance_path, "face.jpg")
	obs.save_source_screenshot(source_uuid, tempfile)

	# Load screenshot into face recognizer
	image = load_image_file(tempfile)
	image_height, image_width = image.shape[:2]

	# Get bounding boxes of faces
	faces = face_locations(image)
	print("faces:", faces)

	os.unlink(tempfile)

	# If at least one face was found,
	if len(faces) > 0:
		top, right, bottom, left = faces[0]
		print(f"face horizontal extent: {left} -- {right}")
		print(f"face vertical extent: {top} -- {bottom}")

		face_width = right - left
		face_height = bottom - top
		print(f"face dimensions: {face_width} {face_height}")

		# Face bbox encloses the eyes, nose, and mouth. Expand above and below
		# by an amound found generally sufficient to include the forhead above
		# and the top of the breast below.
		bust_top = max(top - face_height * bust_forehead_allowance, 0)
		bust_bottom = min(bottom + face_height * bust_breast_allowance, frame_height)
		bust_height = bust_bottom - bust_top
		print(f"bust vertical extent: {bust_top} -- {bust_bottom} ({bust_height})")

		# Find the center of this expanded bounding box on which we will center the crop frame.
		x = (left + right) / 2
		y = (bust_top + bust_bottom) / 2
		print(f"bust center pos: {x} {y}")

		# Find the space to be cropped off the frame above and below.
		free_top = bust_top
		free_bottom = image_height - bust_bottom
		print(f"vertical distances to bust edges: {free_top} {free_bottom}")

		# Find the space to be cropped off the left and right assuming a 16:9 frame.
		half_bust_frame_width = bust_height * frame_width / frame_height / 2
		print(f"half bust frame width: {half_bust_frame_width}")
		free_left = max(x - half_bust_frame_width, 0)
		free_right = max(frame_width - x - half_bust_frame_width, 0)
		print(f"horizontal distances to edges of framed bust: {free_left} {free_right}")

		# Compute X and Y shift slider positions
		x = free_left / (free_left + free_right)
		y = free_top / (free_top + free_bottom)
		print(f"Shifts: {x} {y}")

		return (
			int(x * 100),								# X
			int((1.0 - y) * 100),						# Y (inverted)
			max(frame_height / bust_height, 1.0)		# Zoom
			)

	return None

#============================================================================
# Zoom

def get_tracker() -> ZoomTracker|None:
	if not "khplayer-zoom-tracker" in sys.modules:
		return None
	tracker:ZoomTracker = sys.modules["khplayer-zoom-tracker"].zoom_tracker.tracker
	assert type(tracker) is ZoomTracker
	return tracker

@blueprint.route("/scenes/composer/<scene_uuid>/zoom-gallery.svg")
def page_scenes_zoom_gallery_svg(scene_uuid:str):
	"""Zoom gallery screenshot with clickable speaker boxes drawn over it"""
	svg = render_template("khplayer/scenes_composer_zoom_gallery.svg",
		tracker = get_tracker(),
		)
	return Response(svg, mimetype="image/svg+xml")

@blueprint.route("/scenes/composer/<scene_uuid>/zoom-gallery.png")
def page_scenes_zoom_gallery_png(scene_uuid:str):
	"""Screenshot of Zoom gallery"""
	image:BytesIO = get_tracker().get_gallery_image()
	return send_file(image, mimetype="image/jpeg")

@blueprint.route("/scenes/composer/<scene_uuid>/zoom-select", methods=["POST"])
def page_scenes_zoom_select(scene_uuid:str):
	"""User clicked on participant image"""
	pos = int(request.args.get("pos"))
	get_tracker().set_speaker_index(pos)
	def update_thumbnails():
		sleep(1.0)
		scene_items:list[SceneItem] = []
		for scene_item in obs.get_scene_item_list(scene_uuid=scene_uuid):
			if scene_item["inputKind"] == "khplayer-zoom-participant":
				scene_items.append(SceneItem(scene_item))
		turbo.push(render_template("khplayer/scenes_composer_event_thumbnail.html", scene_items=scene_items))
	run_in_background(update_thumbnails)
	return {"result":"OK"}
