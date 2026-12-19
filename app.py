import asyncio
import discord
import os
# from curl_cffi import requests
import requests
import re
import datetime
import random

from pymongo.mongo_client import MongoClient
from discord import FFmpegOpusAudio
from discord.ext import commands
from discord.utils import get as dget
# from youtube_dl import YoutubeDL
from yt_dlp import YoutubeDL

# from curl_cffi import requests as req_curl

# Imports for unblocking the blocking functions
import functools
import typing
import time
import shutil
import subprocess
import tempfile

# from dotenv import load_dotenv
# load_dotenv()

# -------------------------------------------
# MongoDB connection
# -------------------------------------------

uri = os.environ.get('MONGODB_URI')
password = os.environ.get('MONGODB_PASSWORD')

client = MongoClient(uri, username='admin', password=password)

# -------------------------------------------
# YouTube cookies (optional fallback for authentication)
# -------------------------------------------
# Write cookies from environment variable to file if present
youtube_cookies = os.environ.get('YOUTUBE_COOKIES')
if youtube_cookies:
	with open('cookies.txt', 'w') as f:
		f.write(youtube_cookies)
	print('YouTube cookies loaded from environment variable', flush=True)
else:
	print('No YouTube cookies set (using POT provider for authentication)', flush=True)

# Check for required binaries
node_path = shutil.which('node')
if node_path:
	result = subprocess.run(['node', '--version'], capture_output=True, text=True)
	print(f'Node.js found: {node_path} ({result.stdout.strip()})', flush=True)
else:
	print('WARNING: Node.js not found - yt-dlp may fail to extract YouTube audio', flush=True)

# yt-dlp is pinned to a nightly and bumped by CI, so the running version is the first
# thing worth knowing when extraction starts failing
try:
	from yt_dlp.version import __version__ as ytdlp_version
	print(f'yt-dlp version: {ytdlp_version}', flush=True)
except Exception as e:
	print(f'WARNING: could not read yt-dlp version ({e})', flush=True)

ffmpeg_path = shutil.which('ffmpeg')
if ffmpeg_path:
	result = subprocess.run(['ffmpeg', '-version'], capture_output=True, text=True)
	version_line = result.stdout.split('\n')[0] if result.stdout else 'unknown'
	print(f'FFmpeg found: {ffmpeg_path} ({version_line})', flush=True)
else:
	print('WARNING: FFmpeg not found - audio playback will fail', flush=True)

users = client.theme_songsDB.userData

# -------------------------------------------
# Constants
# -------------------------------------------
# POT provider URL (for bypassing YouTube bot detection)
pot_provider_url = os.environ.get('POT_PROVIDER_URL', 'http://127.0.0.1:4416')
print(f'POT Provider URL: {pot_provider_url}', flush=True)

# Confirm the POT server is actually up. Without it yt-dlp silently drops to
# whatever player clients still work unauthenticated, which plays some videos
# and fails others with "Requested format is not available" - a failure that
# otherwise only shows up as a yt-dlp warning buried in the extraction logs.
try:
	pot_ping = requests.get(f'{pot_provider_url}/ping', timeout=5)
	pot_ping.raise_for_status()
	print(f'POT provider reachable: {pot_ping.text.strip()}', flush=True)
except Exception as e:
	print(f'WARNING: POT provider unreachable at {pot_provider_url} ({e}). '
	      'YouTube extraction will fall back to unauthenticated player clients '
	      'and some videos will fail to play.', flush=True)

# Options for YoutubeDL
YDL_OPTIONS = {
	'format': 'bestaudio[acodec=opus]/bestaudio[acodec=aac]/bestaudio/best',  # Prefer Opus to avoid re-encoding
	'noplaylist': True,
	'skip_download': True,
	'quiet': True,
	'no_warnings': False,
	'extractor_args': {
		'youtube': {},
		'youtubepot-bgutilhttp': {'base_url': [pot_provider_url]},  # POT provider endpoint
	},
	'remote_components': ['ejs:github'],  # JS challenge solver for n-parameter deobfuscation
	'js_runtimes': {'node': {}},  # Node.js runtime for executing challenge solver scripts
}

# Add cookies if available (needed alongside POT for audio format access)
if os.path.exists('cookies.txt'):
	YDL_OPTIONS['cookiefile'] = 'cookies.txt' 

# Extraction attempts, in order, as (player_clients, send_cookies) pairs. The default
# (POT-backed) clients work for most videos, but a video that YouTube won't serve to
# this session fails with "The page needs to be reloaded" or exposes only PO-token-gated
# formats ("Requested format is not available" / "Only images are available"). Retrying
# with other clients recovers those.
#
# The cookie flag matters as much as the client: yt-dlp drops any client whose
# SUPPORTS_COOKIES is False as soon as it sees authenticated cookies, logging
# 'Skipping client "android" since it does not support cookies'. So the android and ios
# attempts only actually run when the cookiefile is left off, and those two are often
# the only clients still serving audio formats.
client_fallbacks = [
	(None, True),             # Default clients, signed in
	(None, False),            # Default clients, anonymous
	(['android'], False),     # Skipped entirely if cookies are sent
	(['ios'], False),         # Skipped entirely if cookies are sent
	(['tv'], True),
	(['web_safari'], True),
]

# Builds yt-dlp options for one attempt from client_fallbacks. Returns (label, options).
def build_ydl_options(clients, send_cookies: bool, **overrides):
	extractor_args = {k: dict(v) for k, v in YDL_OPTIONS.get('extractor_args', {}).items()}
	if clients is not None:
		extractor_args.setdefault('youtube', {})['player_client'] = list(clients)

	options = {**YDL_OPTIONS, 'extractor_args': extractor_args, **overrides}
	if not send_cookies:
		options.pop('cookiefile', None)

	label = 'default' if clients is None else ','.join(clients)
	label += '+cookies' if send_cookies and 'cookiefile' in options else '/anon'
	return (label, options)

# Default theme song duration variables
min_theme_song_duration = 1.0
max_theme_song_duration = 20.0
default_theme_song_duration = 10.0

# Discord caps a select menu at 25 options
max_select_options = 25

# Budget for the cycle listing in /print. Discord caps a message at 2000 characters
# and /print can print a cycle, a theme song and an outro in the same reply.
max_cycle_listing_chars = 1200
max_cycle_title_chars = 70

# Cooldown constants
cooldown_voice_join = 60.0

# Audio cache
# On Railway this path is a persistent 5 GB volume (worker-volume), so the cache
# survives redeploys. The cap is by size, not file count: files are the whole video's
# audio (roughly 1 MB per minute), so one long video can outweigh dozens of short ones.
CACHE_DIR = '/tmp/theme_cache'
MAX_CACHE_BYTES = 4 * 1024**3  # Headroom below the volume's 5 GB
os.makedirs(CACHE_DIR, exist_ok=True)

# Default user used for confirming bot login via DM
default_log_user = 318887467707138051

# -------------------------------------------
# Bot setup
# -------------------------------------------

# Set intents (read members in guild)
intents = discord.Intents.default()
intents.members = True
intents.voice_states = True

commands_synced = False

# Setup bot attributes
bot = commands.Bot(
	command_prefix="$",
	description="Plays a unique theme song for each user in the server.",
	help_command=commands.DefaultHelpCommand(no_category="Theme song commands"),
	intents=intents,
	chunk_guilds_at_startup=False  # Don't fetch all members on startup to avoid rate limits
)

# ------------------------------------------
# Unblocking functions for scaling
# ------------------------------------------
# Python > 3.9
# def to_thread(func: typing.Callable) -> typing.Coroutine:
# 	@functools.wraps(func)
# 	async def wrapper(*args, **kwargs):
# 		return await asyncio.to_thread(func, *args, **kwargs)
# 	return wrapper

# Python < 3.9
def to_thread(func: typing.Callable) -> typing.Coroutine:
	@functools.wraps(func)
	async def wrapper(*args, **kwargs):
		wrapped = functools.partial(func, *args, **kwargs)
		return await bot.loop.run_in_executor(None, wrapped)
	return wrapper

# -------------------------------------------
# Helper methods
# -------------------------------------------
# Find a guild member by name, falling back to API fetch if not in cache
async def find_member(guild: discord.Guild, name: str):
	member = guild.get_member_named(name)
	if member:
		return member
	# Not in cache — search via API
	async for m in guild.fetch_members(limit=None):
		if m.name == name or (m.nick and m.nick == name):
			return m
	return None

# Search YoutubeDL for query/url and returns (info, url, http_headers)
# Walks the same client/cookie fallbacks as download_audio, so /set and /add-to-cycle
# don't reject a video that playback would have been able to fetch.
def search(query: str):
	# Resolve whether the query is a URL or a search term once, up front.
	is_url = True
	try:
		requests.get(query, timeout=5)
	except requests.exceptions.RequestException:
		is_url = False
	target = query if is_url else f"ytsearch:{query}"

	for clients, send_cookies in client_fallbacks:
		label, options = build_ydl_options(clients, send_cookies)

		with YoutubeDL(options) as ydl:
			try:
				info = ydl.extract_info(target, download=False)
			except Exception as e:
				print(f'yt-dlp extraction error (client={label}): {e}', flush=True)
				continue

			if not info:
				continue

			if not is_url and 'entries' in info:
				if not info['entries']:
					# An empty result is the search failing, not the client failing
					print(f'No search results for: {query}', flush=True)
					return (None, None, None)
				info = info['entries'][0]

			# Get the best audio URL - prefer opus but accept any audio format
			url = info.get('url')
			http_headers = info.get('http_headers', {})
			if not url:
				for fmt in info.get('formats', []):
					if fmt.get('acodec') and fmt.get('acodec') != 'none':
						url = fmt.get('url')
						http_headers = fmt.get('http_headers', http_headers)
						if fmt.get('acodec') == 'opus':
							break  # Prefer opus if available

			if url:
				print(f'Found audio URL for: {query} (client={label})', flush=True)
				return (info, url, http_headers)

			print(f'No audio format available (client={label}) for: {query}', flush=True)

	print(f'Could not find audio URL for: {query}', flush=True)
	return (None, None, None)

# Extract YouTube video ID from a URL
def get_video_id(query: str):
	match = re.search(r'youtu\.be/([a-zA-Z0-9_-]{11})', query)
	if match:
		return match.group(1)
	match = re.search(r'[?&]v=([a-zA-Z0-9_-]{11})', query)
	if match:
		return match.group(1)
	match = re.search(r'embed/([a-zA-Z0-9_-]{11})', query)
	if match:
		return match.group(1)
	return None

# Evict least recently used files until the cache fits in MAX_CACHE_BYTES.
# keep is never evicted: it's the file that was just cached and is about to play.
def _evict_cache(keep: str = None):
	files = []
	total = 0
	for f in os.listdir(CACHE_DIR):
		path = os.path.join(CACHE_DIR, f)
		# Downloads run in parallel threads, so another eviction may remove a file
		# between listing and stat/unlink
		try:
			if os.path.isfile(path):
				st = os.stat(path)
				files.append((st.st_mtime, st.st_size, path))
				total += st.st_size
		except FileNotFoundError:
			pass
	if total <= MAX_CACHE_BYTES:
		return
	files.sort()
	for _, size, path in files:
		if total <= MAX_CACHE_BYTES:
			break
		if path == keep:
			continue
		try:
			os.unlink(path)
			total -= size
			print(f'Evicted from cache: {path} ({size} bytes)', flush=True)
		except FileNotFoundError:
			pass

# Download audio from YouTube, using cache when available
# Returns (info_dict, filepath)
def download_audio(query: str):
	video_id = get_video_id(query)

	# Check cache
	if video_id:
		for f in os.listdir(CACHE_DIR):
			if f.startswith(video_id + '.'):
				filepath = os.path.join(CACHE_DIR, f)
				os.utime(filepath)  # Touch for LRU
				print(f'Cache hit: {filepath}', flush=True)
				return ({}, filepath)

	# Cache miss — download
	tmp_dir = tempfile.mkdtemp(prefix='theme_')

	# Resolve whether the query is a URL or a search term once, up front.
	is_url = True
	try:
		requests.get(query, timeout=5)
	except requests.exceptions.RequestException:
		is_url = False
	target = query if is_url else f"ytsearch:{query}"

	for clients, send_cookies in client_fallbacks:
		label, download_opts = build_ydl_options(
			clients, send_cookies,
			format='bestaudio/best',
			skip_download=False,
			outtmpl=os.path.join(tmp_dir, '%(id)s.%(ext)s'),
		)

		with YoutubeDL(download_opts) as ydl:
			try:
				info = ydl.extract_info(target, download=True)
				if not is_url and 'entries' in info:
					if info['entries']:
						info = info['entries'][0]
					else:
						print(f'No search results for: {query}', flush=True)
						shutil.rmtree(tmp_dir, ignore_errors=True)
						return (None, None)

				filepath = ydl.prepare_filename(info)
				if not os.path.exists(filepath):
					print(f'Downloaded file not found (client={label}): {filepath}', flush=True)
					continue

				# Move to cache
				if video_id:
					ext = os.path.splitext(filepath)[1]
					cache_path = os.path.join(CACHE_DIR, f'{video_id}{ext}')
					shutil.move(filepath, cache_path)
					# Stamp it as just used: the move keeps the downloaded file's mtime,
					# which isn't when it entered the cache, and eviction goes by mtime
					os.utime(cache_path)
					shutil.rmtree(tmp_dir, ignore_errors=True)
					_evict_cache(keep=cache_path)
					print(f'Cached: {cache_path} (client={label})', flush=True)
					return (info, cache_path)

				print(f'Downloaded audio to: {filepath} (client={label})', flush=True)
				return (info, filepath)
			except Exception as e:
				print(f'yt-dlp download error (client={label}): {e}', flush=True)
				continue

	print(f'All download attempts failed for: {query}', flush=True)
	shutil.rmtree(tmp_dir, ignore_errors=True)
	return (None, None)

# Gets theme song of given member from database
def get_member_theme_song(member: discord.Member):
	member_obj = users.find_one({"_id": str(member.id)})
	if member_obj and "theme_song" in member_obj:
		print(f'Member {member.name} found in database.')
		return member_obj["theme_song"]

	print(f'Could not find member {member.name}.')

# Gets outro song of given member from database
def get_member_outro_song(member: discord.Member):
	member_obj = users.find_one({"_id": str(member.id)})
	if member_obj and "outro_song" in member_obj:
		print(f'Member {member.name} found in database.')
		return member_obj["outro_song"]

	print(f'Could not find member {member.name}.')

# Gets theme song duration of given member from database
# Returns the number of seconds to play the theme song for
def get_member_song_duration(member: discord.Member):

	# Find user by id that has a duration
	member_with_duration = users.find_one({"_id": str(member.id), "duration": { "$exists": True }})
	if member_with_duration:
		print(f'Song duration of member {member.name} found in database.')
		return float(member_with_duration["duration"])
	print('Could not find member song duration. Default is 10 seconds.')

	# User duration not found, set their duration to default
	users.update_one({"_id": str(member.id)}, { "$set": {"duration": str(default_theme_song_duration)} }, upsert=True)
	return default_theme_song_duration

def get_member_outro_duration(member: discord.Member):

	# Find user by id that has a duration
	member_with_duration = users.find_one({"_id": str(member.id), "outro_duration": { "$exists": True }})
	if member_with_duration:
		print(f'Song duration of member {member.name} found in database.')
		return float(member_with_duration["outro_duration"])
	print('Could not find member song duration. Default is 10 seconds.')

	# User duration not found, set their duration to default
	users.update_one({"_id": str(member.id)}, { "$set": {"outro_duration": str(default_theme_song_duration)} }, upsert=True)
	return default_theme_song_duration

# Reads the ?t= start offset out of a YouTube link. Returns 0.0 when there isn't one.
def get_url_start_time(query: str):
	url_start_time = re.search(r"\?t=\d+", query)
	if url_start_time is None:
		return 0.0
	return float(url_start_time.group()[3:])

# Clamps a requested duration so playback never runs past the end of the video.
# Returns the requested duration unchanged when the video length is unknown,
# which is the case for cycle entries added before video_duration was stored.
def clamp_duration_to_video(duration: float, video_duration, start_time: float=0.0):
	if video_duration is None:
		return float(duration)
	try:
		available = float(video_duration) - float(start_time)
	except (TypeError, ValueError):
		return float(duration)
	if available <= 0:
		return float(duration)
	return min(float(duration), available)

# DB CHANGE NEEDED: add theme_song_cycle array field to user documents.
def get_member_song_cycle(member: discord.Member):
	member_obj = users.find_one({"_id": str(member.id), "theme_song_cycle": { "$exists": True }})
	if member_obj:
		print(f'Song cycle of member {member.name} found in database.')
		return member_obj.get("theme_song_cycle", [])
	print(f'Could not find member song cycle for {member.name}.')
	return []

def add_to_cycle(member: discord.Member, url: str, duration: float, title: str, video_duration=None, start_time: float=0.0):
	song_obj = {"url": str(url), "duration": float(duration), "title": str(title), "start_time": float(start_time)}
	# Stored so a later duration change can be clamped without re-fetching the video
	if video_duration is not None:
		song_obj["video_duration"] = float(video_duration)
	users.update_one({"_id": str(member.id)}, { "$push": {"theme_song_cycle": song_obj} }, upsert=True)
	return song_obj

def remove_from_cycle(member: discord.Member, index: int):
	song_cycle = get_member_song_cycle(member)
	if not song_cycle:
		return None
	if index < 0 or index >= len(song_cycle):
		return None
	removed_song = song_cycle.pop(index)
	users.update_one({"_id": str(member.id)}, { "$set": {"theme_song_cycle": song_cycle} }, upsert=True)
	return removed_song

# Sets every cycle song's duration for the given member, clamped per song to the
# video length. Returns number of songs updated.
def set_cycle_durations(member: discord.Member, new_duration: float):
	song_cycle = get_member_song_cycle(member)
	if not song_cycle:
		return 0
	for song in song_cycle:
		song["duration"] = clamp_duration_to_video(new_duration, song.get("video_duration"), song.get("start_time", 0.0))
	users.update_one({"_id": str(member.id)}, { "$set": {"theme_song_cycle": song_cycle} }, upsert=True)
	print(f'Set duration of {len(song_cycle)} cycle songs for {member.name} to {str(new_duration)}.')
	return len(song_cycle)

# Sets one cycle song's duration by index. Returns the updated song, or None if the
# index is out of range. The stored duration is clamped to the video length.
def set_cycle_song_duration(member: discord.Member, index: int, new_duration: float):
	song_cycle = get_member_song_cycle(member)
	if not song_cycle or index < 0 or index >= len(song_cycle):
		return None
	song = song_cycle[index]
	song["duration"] = clamp_duration_to_video(new_duration, song.get("video_duration"), song.get("start_time", 0.0))
	users.update_one({"_id": str(member.id)}, { "$set": {"theme_song_cycle": song_cycle} }, upsert=True)
	print(f'Set duration of cycle song {str(index + 1)} for {member.name} to {str(song["duration"])}.')
	return song

def clear_cycle(member: discord.Member):
	users.update_one({"_id": str(member.id)}, { "$unset": {"theme_song_cycle": ""} }, upsert=True)

# Adds or changes member's theme song in database
def set_member_theme_song(member: discord.Member, new_theme: str):
	users.update_one({"_id": str(member.id)}, { "$set": {"theme_song": str(new_theme)}}, upsert=True)
	print(f'Setting {member.name}\'s theme song to {new_theme}. Their ID is {str(member.id)}.')

# Adds or changes member's outro song in database
def set_outro_song(member: discord.Member, new_outro: str):
	users.update_one({"_id": str(member.id)}, {"$set": {"outro_song": str(new_outro)}}, upsert=True)
	print(f'Setting {member.name}\'s theme song to {new_outro}. Their ID is {str(member.id)}.')

# Adds or changes member's theme song duration in database
def set_member_song_duration(member: discord.Member, new_duration: float):
	if users.find_one({"_id": str(member.id)}):
		print(f'Setting {member.name}\'s song duration to {str(new_duration)}. Their ID is {str(member.id)}.')
		users.update_one({"_id": str(member.id)}, { "$set": {"duration": str(new_duration)} }, upsert=True)
		return True
	else:
		print(f'Member {member.name} not found in the database. Duration not added.')
		return False

# Adds or changes member's outro duration in database
def set_outro_duration(member: discord.Member, new_duration: float):
	if users.find_one({"_id": str(member.id)}):
		print(f'Setting {member.name}\'s song duration to {str(new_duration)}. Their ID is {str(member.id)}.')
		users.update_one({"_id": str(member.id)}, { "$set": {"outro_duration": str(new_duration)} }, upsert=True)
		return True
	else:
		print(f'Member {member.name} not found in the database. Duration not added.')
		return False

# Removes member from database
def delete_member_theme_song(member: discord.Member):
	users.delete_one({"_id": str(member.id)})

# Convert youtube short link to cleaned youtube link
def convert_yt_short(url: str):
	return url.replace('shorts/', 'watch?v=').replace('?feature=share', '')

# Plays audio of youtube video in member's voice channel via FFmpegOpusAudio
# @to_thread
def playAudio(voice: discord.VoiceClient, videoSource, duration: float):
# async def playAudio(voice: discord.VoiceClient, source: str, FFMPEG_OPTIONS: dict[str, str], duration: float):
	# Play audio from youtube video
	# videoSource = await FFmpegOpusAudio.from_probe(source, **FFMPEG_OPTIONS, method='fallback') # TODO: check if method fallback helps
	# videoSource = await FFmpegOpusAudio.from_probe(source, **FFMPEG_OPTIONS)
	# voice.is_playing()
	voice.stop() # TODO check if better
	voice.play(videoSource)

	# voice.play() only starts the player thread; a source that dies immediately (bad
	# file, ffmpeg exiting on a seek past the end) still looks like a successful call.
	# Report what the player is actually doing at both ends of the window.
	print(f'Playback started: is_playing={str(voice.is_playing())} for {str(duration)}s', flush=True)

	# Play for constant amount of time (seconds)
	time.sleep(duration)

	# False here means the source ran out early - the clip was shorter than the
	# requested duration, or ffmpeg produced nothing at all
	print(f'Playback window over: is_playing={str(voice.is_playing())}', flush=True)

	voice.stop()

	# bot.loop.create_task(voice.disconnect())
	# bot.loop.run_in_executor(None, voice.disconnect)
	
	# # Disconnect from current voice channel
	# await voice.disconnect()

async def play(member: discord.Member, query: str, duration: float):
	if query is None:
		return

	# The member can leave voice before we get here (e.g. /outro after already leaving)
	if member.voice is None or member.voice.channel is None:
		print(f'Skipping playback for {member.name}: not in a voice channel', flush=True)
		return
	channel = member.voice.channel

	# Without these, connect() doesn't fail fast - Discord ignores the request and the
	# handshake sits for 30s before "Timed out connecting to voice". Check up front so
	# we don't download a song we can't play.
	perms = channel.permissions_for(member.guild.me)
	missing = [name for name in ('view_channel', 'connect', 'speak') if not getattr(perms, name)]
	if missing:
		print(f'Skipping playback for {member.name}: missing {", ".join(missing)} in channel '
		      f'{channel.id} ({channel.name}) of {member.guild.name}', flush=True)
		return
	if channel.user_limit and len(channel.members) >= channel.user_limit and not perms.move_members:
		print(f'Skipping playback for {member.name}: channel {channel.id} is full', flush=True)
		return

	tmp_file = None
	try:
		# Download audio from YouTube to a temp file. yt-dlp is blocking, so it runs in a
		# thread - on the event loop it stalls every other guild's joins and commands
		# (and the gateway heartbeat) for as long as the download and fallbacks take.
		video, tmp_file = await asyncio.to_thread(download_audio, query)
		if video is None or tmp_file is None:
			print(f'Failed to download audio for {member.name}: {query}', flush=True)
			return

		# Re-read: the member may have left or moved during the download
		if member.voice is None or member.voice.channel is None:
			print(f'Skipping playback for {member.name}: left voice during download', flush=True)
			return
		channel = member.voice.channel

		voice: discord.VoiceClient = dget(bot.voice_clients, guild=member.guild)

		# Join the channel that the member is connected to
		if voice and voice.is_connected():
			await voice.move_to(channel)
		else:
			voice = await channel.connect()

		# Options for FFmpeg (no HTTP options needed for local files)
		url_start_time = re.search(r"\?t=\d+", query)

		if (url_start_time is None):
			FFMPEG_OPTIONS = {
				'options': '-vn'
			}
		else:
			start_time = float(url_start_time.group()[3:])
			end_time = start_time + duration
			print(f'start time: {str(datetime.timedelta(seconds=start_time))}\nduration: {str(duration)}\nend time: {str(end_time)}')
			FFMPEG_OPTIONS = {
				'before_options': f'-ss {str(datetime.timedelta(seconds=start_time))} -accurate_seek',
				'options': f'-vn -to {str(datetime.timedelta(seconds=end_time))}'
			}

		# Play audio from downloaded file
		print(f'Playing {tmp_file} ({str(os.path.getsize(tmp_file))} bytes) in '
		      f'{channel.name} for {str(duration)}s, ffmpeg opts={str(FFMPEG_OPTIONS)}', flush=True)
		videoSource = FFmpegOpusAudio(tmp_file, **FFMPEG_OPTIONS)

		await bot.loop.run_in_executor(None, playAudio, voice, videoSource, duration)

		await voice.disconnect()

	except Exception as e:
		# repr, not str: TimeoutError and friends stringify to an empty message
		print(f'Error playing audio for {member.name}: {e!r}', flush=True)
		# Ensure we disconnect if connected
		voice = dget(bot.voice_clients, guild=member.guild)
		if voice and voice.is_connected():
			try:
				await voice.disconnect()
			except Exception:
				pass
	finally:
		# Clean up temp files that aren't in the cache
		if tmp_file and os.path.exists(tmp_file) and not tmp_file.startswith(CACHE_DIR):
			try:
				shutil.rmtree(os.path.dirname(tmp_file), ignore_errors=True)
			except Exception:
				pass

# Direct messaging for logging
# @to_thread
async def send_message_to_user(message: str, user_id: int=default_log_user):
	user = bot.get_user(user_id)
	print(user)
	if user:
		await user.send(message)
	return

async def change_theme_user(interaction: discord.Interaction, user: typing.Union[discord.User, discord.Member], song: str, theme_song_duration: float=default_theme_song_duration):
	print(f'change_theme triggered. Changing {user.name}\'s theme song to {song} with duration {str(theme_song_duration)}')

	# Defer the response immediately since yt-dlp extraction can take a while
	await interaction.response.defer(ephemeral=True)

	# If song link is a youtube short, convert to correct youtube link
	if 'shorts' in song and 'http' in song:
		song = convert_yt_short(song)

	if float(theme_song_duration) < min_theme_song_duration or float(theme_song_duration) > max_theme_song_duration:
		await interaction.followup.send(f'💢 Song duration must be between {str(min_theme_song_duration)} and {str(max_theme_song_duration)}.', ephemeral=True)
		return

	# Search for the video first to validate it exists
	video, source, _ = await asyncio.to_thread(search, song)
	if video is None or source is None:
		await interaction.followup.send(f'❌ Could not find video: {song}', ephemeral=True)
		return

	# If video duration is shorter than theme song duration, set it to video duration
	url_start_time = re.search(r"\?t=\d+", song)
	if (url_start_time is None):
		start_time = 0.0
	else:
		start_time = float(url_start_time.group()[3:])

	video_duration = video['duration']
	if theme_song_duration > float(video_duration):
		theme_song_duration = float(video_duration)
	elif start_time + theme_song_duration > float(video_duration):
		theme_song_duration = float(video_duration) - start_time

	# Only save to database after validation passes
	set_member_theme_song(user, song)
	if set_member_song_duration(user, theme_song_duration):
		username = "Your" if interaction.user.id == user.id else f'{user.display_name}\'s'
		reply = f'✅ {username} theme song is now {song}.\n⏱ It will play for {str(theme_song_duration)} seconds.'
		# A cycle wins over the single theme song on join, so setting a song while one
		# exists looks like the bot ignored the command. Say so instead of staying quiet.
		song_cycle = get_member_song_cycle(user)
		if song_cycle:
			pronoun = 'you' if interaction.user.id == user.id else 'they'
			reply += (f'\n\n⚠️ This song will **not** play on join: {"your" if interaction.user.id == user.id else "their"} '
			          f'theme song cycle has {str(len(song_cycle))} song{"" if len(song_cycle) == 1 else "s"} in it and '
			          f'a cycle takes priority. Run `/clear-cycle` if {pronoun} want this song to play instead.')
		await interaction.followup.send(reply, ephemeral=True)
	else:
		await interaction.followup.send('❌ Duration not set. Cannot set a duration without a theme song.', ephemeral=True)

async def change_outro_user(interaction: discord.Interaction, user: typing.Union[discord.User, discord.Member], song: str, outro_duration: float=default_theme_song_duration):
	print(f'change outro theme triggered. Changing {user.name}\'s outro to {song} with duration {str(outro_duration)}')

	# Defer the response immediately since yt-dlp extraction can take a while
	await interaction.response.defer(ephemeral=True)

	# If song link is a youtube short, convert to correct youtube link
	if 'shorts' in song and 'http' in song:
		song = convert_yt_short(song)

	if float(outro_duration) < min_theme_song_duration or float(outro_duration) > max_theme_song_duration:
		await interaction.followup.send(f'💢 Outro duration must be between {str(min_theme_song_duration)} and {str(max_theme_song_duration)}.', ephemeral=True)
		return

	# Search for the video first to validate it exists
	video, source, _ = await asyncio.to_thread(search, song)
	if video is None or source is None:
		await interaction.followup.send(f'❌ Could not find video: {song}', ephemeral=True)
		return

	# If video duration is shorter than outro duration, set it to video duration
	url_start_time = re.search(r"\?t=\d+", song)
	if (url_start_time is None):
		start_time = 0.0
	else:
		start_time = float(url_start_time.group()[3:])

	video_duration = video['duration']
	if outro_duration > float(video_duration):
		outro_duration = float(video_duration)
	elif start_time + outro_duration > float(video_duration):
		outro_duration = float(video_duration) - start_time

	# Only save to database after validation passes
	set_outro_song(user, song)
	if set_outro_duration(user, outro_duration):
		username = "Your" if interaction.user.id == user.id else f'{user.display_name}\'s'
		await interaction.followup.send(f'✅ {username} outro is now {song}.\n⏱ It will play for {str(outro_duration)} seconds.', ephemeral=True)
	else:
		await interaction.followup.send('❌ Duration not set. Cannot set a duration without an outro.', ephemeral=True)

# -------------------------------------------
# Events
# -------------------------------------------
# Runs when bot is ready
@bot.event
async def on_ready():
	print(f'Logged in as {bot.user}')
	await bot.change_presence(activity = discord.Activity(type=discord.ActivityType.listening, name=f'Back online! | /help'))
	await send_message_to_user(f'Logged in as {bot.user}')

cooldown_voice_join_v2 = commands.CooldownMapping.from_cooldown(1, 60.0, commands.BucketType.guild)

# def get_ratelimit(member: discord.Member):
# 	bucket = cooldown_voice_join_v2
# 	print('cooldown bucket: ', bucket)
# 	return bucket.update_rate_limit()

# last_executed = time.time()
# def start_event_cooldown():
# 	if last_executed + cooldown_voice_join < time.time():
# 		last_executed = time.time()
# 		return True
# 	return False

# Runs when a voice channel updates
@bot.event
# @commands.Cog.listener()
# @commands.cooldown(1, 60.0, commands.BucketType.guild)
async def on_voice_state_update(member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
	# Don't do anything if a bot joins
	if member.bot:
		return

	# Runs if member is here now that wasn't before (i.e. member joined)
	if not before.channel and after.channel:
		# ratelimit = get_ratelimit(member)
		# print('ratelimit: ', ratelimit)
		# if ratelimit:
		# 	return

		print(f'{str(member.name)} has joined voice channel {member.voice.channel.name} in server: {member.guild.name}', flush=True)
		song_cycle = get_member_song_cycle(member)
		if song_cycle:
			selected = random.choice(song_cycle)
			cycle_url = selected.get("url")
			cycle_duration = selected.get("duration", default_theme_song_duration)
			if cycle_url:
				# The cycle overrides theme_song, so name the pick - otherwise the log
				# gives no hint why a song the user just set isn't the one playing
				print(f'Cycle pick for {member.name}: {selected.get("title") or cycle_url} '
				      f'({cycle_url}) for {str(cycle_duration)}s, out of {str(len(song_cycle))} songs', flush=True)
				await play(member, cycle_url, float(cycle_duration))
				return
		print(f'No cycle for {member.name}, falling back to single theme song', flush=True)

		url = get_member_theme_song(member)
		if url is not None:
			await play(member, url, get_member_song_duration(member))

# -------------------------------------------
# Commands
# -------------------------------------------
@bot.tree.command(
	name="sync",
	description="Sync bot commands (Server owner only)"
)
@discord.app_commands.checks.cooldown(1, 60, key=lambda i: (i.guild_id, i.user.id))
async def sync(interaction: discord.Interaction):
	if interaction.user.id != default_log_user:
		await interaction.response.send_message("You must be the server owner to use this command.", ephemeral=True)
		return

	await interaction.response.defer(ephemeral=True)

	# Commands are registered globally only. A guild-scoped copy would show up in the
	# picker alongside the global one, so clear any leftovers before syncing. This is a
	# no-op once they're gone, so it keeps itself clean. Skipped in DMs, where
	# interaction.guild is None and clear_commands would wipe the global commands.
	if interaction.guild is not None:
		bot.tree.clear_commands(guild=interaction.guild)
		await bot.tree.sync(guild=interaction.guild)

	synced_commands = await bot.tree.sync()

	await interaction.followup.send(f'✅ Synced {str(len(synced_commands))} commands.', ephemeral=True)
	await send_message_to_user(f'Synced commands: {synced_commands}')

async def user_autocomplete(interaction: discord.Interaction, current: str):
	# Member lookup needs a guild, which DMs don't have
	if interaction.guild is None:
		return []
	# Fetch members matching the query instead of relying on cache
	if current:
		members = []
		async for member in interaction.guild.fetch_members(limit=25):
			if current.lower() in member.name.lower():
				members.append(member)
	else:
		members = []
		async for member in interaction.guild.fetch_members(limit=25):
			members.append(member)
	# Usernames are unique, so they can never collide as duplicate choice names
	return [discord.app_commands.Choice(name=m.name, value=m.name) for m in members[:25]]

# Prints author's theme song
# If author inputted another user's name, print that user's theme song instead
@bot.tree.command(
	name="print",
	description="Print the user's theme song and its duration, as well as the outro and its duration.",
)
@discord.app_commands.checks.cooldown(1, 60, key=lambda i: (i.guild_id, i.user.id))
@discord.app_commands.autocomplete(user=user_autocomplete)
async def print_theme(interaction: discord.Interaction, user: str=None):
	# No user given means print the caller's own settings
	if user:
		if interaction.guild is None:
			await interaction.response.send_message('❌ Looking up another user only works in a server.', ephemeral=True)
			return
		member = await find_member(interaction.guild, user)
		if member is None:
			await interaction.response.send_message(f'Could not find user {user}.', ephemeral=True)
			return
		print(f'print_theme printing theme song of other user {member.name}')
	else:
		member = interaction.user
		print(f'print_theme triggered with user: {member.name}')

	theme_song = get_member_theme_song(member)
	outro = get_member_outro_song(member)
	song_cycle = get_member_song_cycle(member)

	# The duration getters write a default back to the database, so only ask for a
	# duration once we know there's actually a song to play
	# Same "Your"/"<name>'s" phrasing that /set and /set-outro use
	is_self = interaction.user.id == member.id
	username = "Your" if is_self else f'{member.display_name}\'s'

	lines = []
	# A non-empty cycle is what actually plays on join, so it's listed first and the
	# single theme song below it is labelled as unused. Entries are added until the
	# character budget runs out, since a long cycle of long titles would otherwise
	# blow past Discord's 2000-character message limit.
	if song_cycle:
		entries = []
		remaining = max_cycle_listing_chars
		for i, song in enumerate(song_cycle):
			title = str(song.get("title") or song.get("url"))
			if len(title) > max_cycle_title_chars:
				title = title[:max_cycle_title_chars - 1] + '…'
			entry = f'{str(i + 1)}. {title} — {str(song.get("duration", default_theme_song_duration))}s'
			if len(entry) + 1 > remaining:
				break
			remaining -= len(entry) + 1
			entries.append(entry)
		listing = '\n'.join(entries)
		if len(entries) < len(song_cycle):
			listing += f'\n…and {str(len(song_cycle) - len(entries))} more.'
		plural = '' if len(song_cycle) == 1 else 's'
		lines.append(f'🎵🔀 {username} theme song cycle has {str(len(song_cycle))} song{plural}, '
		             f'one plays at random on join:\n{listing}')

	if theme_song and song_cycle:
		lines.append(f'🎵✨ {username} single theme song is {theme_song}\n⏱ It is not used while the cycle above has songs in it.')
	elif theme_song:
		lines.append(f'🎵✨ {username} theme song is {theme_song}\n⏱ It will play for {str(get_member_song_duration(member))} seconds.')
	if outro:
		lines.append(f'🎵👋 {username} outro song is {outro}\n⏱ It will play for {str(get_member_outro_duration(member))} seconds.')

	if not lines:
		if is_self:
			await interaction.response.send_message('❌ You have no theme song or outro set.', ephemeral=True)
		else:
			await interaction.response.send_message(f'❌ {member.display_name} has no theme song or outro set.', ephemeral=True)
		return

	await interaction.response.send_message('\n\n'.join(lines), ephemeral=True)

# Change author's theme song to inputted song
@bot.tree.command(
	name="set",
	description="Change user's theme song to url or search query",
)
@discord.app_commands.checks.cooldown(1, 60, key=lambda i: (i.guild_id, i.user.id))
async def change_theme(interaction: discord.Interaction, song: str, theme_song_duration: float=default_theme_song_duration):
	await change_theme_user(interaction, interaction.user, song, theme_song_duration)

# Change other user's theme song to inputted song if user has administrative permissions
@bot.tree.command(
	name="set-other",
	description="Change *other* user's theme song to url or search query. Be careful with this one!",
)
@discord.app_commands.checks.cooldown(1, 60, key=lambda i: (i.guild_id, i.user.id))
@discord.app_commands.guild_only()
@discord.app_commands.autocomplete(user=user_autocomplete)
@discord.app_commands.default_permissions()
async def change_theme_other(interaction: discord.Interaction, user: str, song: str, theme_song_duration: float=default_theme_song_duration):
	member = await find_member(interaction.guild, user)
	if member is None:
		await interaction.response.send_message(f'Could not find user {user}.', ephemeral=True)
	else:
		await change_theme_user(interaction, member, song, theme_song_duration)

@bot.tree.command(
	name="set-outro",
	description="Change user's outro song to url or search query."
)
@discord.app_commands.checks.cooldown(1, 60, key=lambda i: (i.guild_id, i.user.id))
async def change_outro(interaction: discord.Interaction, song: str, outro_duration: float=default_theme_song_duration):
	await change_outro_user(interaction, interaction.user, song, outro_duration)

@bot.tree.command(
	name="set-outro-other",
	description="Change *other* user's outro song to url or search query. Be careful with this one!"
)
@discord.app_commands.checks.cooldown(1, 60, key=lambda i: (i.guild_id, i.user.id))
@discord.app_commands.guild_only()
@discord.app_commands.autocomplete(user=user_autocomplete)
@discord.app_commands.default_permissions()
async def change_outro_other(interaction: discord.Interaction, user: str, song: str, outro_duration: float=default_theme_song_duration):
	member = await find_member(interaction.guild, user)
	if member is None:
		await interaction.response.send_message(f'Could not find user {user}.', ephemeral=True)
	else:
		await change_outro_user(interaction, member, song, outro_duration)

@bot.tree.command(
	name="add-to-cycle",
	description="Add a song to user's theme song cycle."
)
@discord.app_commands.checks.cooldown(1, 60, key=lambda i: (i.guild_id, i.user.id))
async def add_to_cycle_command(interaction: discord.Interaction, song: str, duration: float=default_theme_song_duration):
	print(f'add_to_cycle triggered. Adding {interaction.user.name}\'s cycle song to {song} with duration {str(duration)}')

	# Defer the response immediately since yt-dlp extraction can take a while
	await interaction.response.defer(ephemeral=True)

	# If song link is a youtube short, convert to correct youtube link
	if 'shorts' in song and 'http' in song:
		song = convert_yt_short(song)

	if float(duration) < min_theme_song_duration or float(duration) > max_theme_song_duration:
		await interaction.followup.send(f'💢 Song duration must be between {str(min_theme_song_duration)} and {str(max_theme_song_duration)}.', ephemeral=True)
		return

	# Search for the video first to validate it exists
	video, source, _ = await asyncio.to_thread(search, song)
	if video is None or source is None:
		await interaction.followup.send(f'❌ Could not find video: {song}', ephemeral=True)
		return

	# If video duration is shorter than theme song duration, set it to video duration.
	# video_duration is missing/None for livestreams, in which case no clamp is applied.
	start_time = get_url_start_time(song)
	video_duration = video.get('duration')
	duration = clamp_duration_to_video(duration, video_duration, start_time)

	title = video.get('title', 'Unknown title')
	add_to_cycle(interaction.user, song, duration, title, video_duration, start_time)
	await interaction.followup.send(f'✅ Added to your cycle:\n🎵 {title}\n🔗 {song}\n⏱ It will play for {str(duration)} seconds.', ephemeral=True)

@bot.tree.command(
	name="cycle",
	description="Print the user's theme song cycle."
)
@discord.app_commands.checks.cooldown(1, 60, key=lambda i: (i.guild_id, i.user.id))
async def print_cycle(interaction: discord.Interaction):
	print(f'cycle triggered with user: {interaction.user.name}')
	song_cycle = get_member_song_cycle(interaction.user)
	if not song_cycle:
		await interaction.response.send_message('❌ Your cycle is empty. Use `/add-to-cycle` to add songs.', ephemeral=True)
		return

	lines = []
	for index, song in enumerate(song_cycle, start=1):
		title = song.get("title", "Unknown title")
		url = song.get("url", "Unknown URL")
		duration = song.get("duration", default_theme_song_duration)
		lines.append(f'{index}. {title}\n🔗 {url}\n⏱ It will play for {str(duration)} seconds.')

	await interaction.response.send_message(f'🎵 Your theme song cycle:\n\n' + '\n\n'.join(lines), ephemeral=True)

@bot.tree.command(
	name="remove-from-cycle",
	description="Remove a song from user's theme song cycle."
)
@discord.app_commands.checks.cooldown(1, 60, key=lambda i: (i.guild_id, i.user.id))
async def remove_from_cycle_command(interaction: discord.Interaction, index: int):
	print(f'remove_from_cycle triggered with user: {interaction.user.name}')
	song_cycle = get_member_song_cycle(interaction.user)
	if not song_cycle:
		await interaction.response.send_message('❌ Your cycle is empty.', ephemeral=True)
		return
	if index < 1 or index > len(song_cycle):
		await interaction.response.send_message(f'❌ Invalid index. Use `/cycle` to view your list (1-{len(song_cycle)}).', ephemeral=True)
		return

	removed_song = remove_from_cycle(interaction.user, index - 1)
	if removed_song:
		title = removed_song.get("title", "Unknown title")
		url = removed_song.get("url", "Unknown URL")
		duration = removed_song.get("duration", default_theme_song_duration)
		await interaction.response.send_message(f'✅ Removed from your cycle:\n🎵 {title}\n🔗 {url}\n⏱ It will play for {str(duration)} seconds.', ephemeral=True)
	else:
		await interaction.response.send_message('❌ Could not remove that index.', ephemeral=True)

@bot.tree.command(
	name="clear-cycle",
	description="Clear the user's theme song cycle."
)
@discord.app_commands.checks.cooldown(1, 60, key=lambda i: (i.guild_id, i.user.id))
async def clear_cycle_command(interaction: discord.Interaction):
	print(f'clear_cycle triggered with user: {interaction.user.name}')
	clear_cycle(interaction.user)
	await interaction.response.send_message('🗑️ Your cycle has been cleared.', ephemeral=True)

# Asks for the new duration once a cycle song has been picked
class CycleDurationModal(discord.ui.Modal, title='Set cycle song duration'):
	def __init__(self, member: discord.Member, index: int, song: dict):
		super().__init__()
		self.member = member
		self.index = index
		self.duration_input = discord.ui.TextInput(
			label='Duration in seconds',
			placeholder=f'Between {str(min_theme_song_duration)} and {str(max_theme_song_duration)}',
			default=str(song.get('duration', default_theme_song_duration)),
			required=True,
			max_length=6
		)
		self.add_item(self.duration_input)

	async def on_submit(self, interaction: discord.Interaction):
		raw_duration = self.duration_input.value.strip()
		try:
			new_duration = float(raw_duration)
		except ValueError:
			await interaction.response.send_message(f'💢 "{raw_duration}" is not a number.', ephemeral=True)
			return

		if new_duration < min_theme_song_duration or new_duration > max_theme_song_duration:
			await interaction.response.send_message(f'💢 Song duration must be between {str(min_theme_song_duration)} and {str(max_theme_song_duration)}.', ephemeral=True)
			return

		updated_song = set_cycle_song_duration(self.member, self.index, new_duration)
		if updated_song is None:
			await interaction.response.send_message('❌ That song is no longer in your cycle. Run `/set-cycle-duration` again.', ephemeral=True)
			return

		title = updated_song.get('title', 'Unknown title')
		applied_duration = updated_song.get('duration', new_duration)
		message = f'✅ Updated:\n🎵 {title}\n⏱ It will now play for {str(applied_duration)} seconds.'
		if applied_duration < new_duration:
			message += f'\n⚠️ Shortened from {str(new_duration)}s because the video is not long enough.'
		await interaction.response.send_message(message, ephemeral=True)

# Dropdown listing the member's cycle so they can pick which song to edit
class CycleSongSelect(discord.ui.Select):
	def __init__(self, member: discord.Member, song_cycle: list):
		self.member = member
		options = []
		for index, song in enumerate(song_cycle[:max_select_options]):
			title = str(song.get('title', 'Unknown title'))
			duration = song.get('duration', default_theme_song_duration)
			options.append(discord.SelectOption(
				label=f'{str(index + 1)}. {title}'[:100],
				description=f'Currently {str(duration)} seconds'[:100],
				value=str(index)
			))
		super().__init__(placeholder='Choose a song to change the duration of...', min_values=1, max_values=1, options=options)

	async def callback(self, interaction: discord.Interaction):
		index = int(self.values[0])
		# Re-read in case the cycle changed while the menu was open
		song_cycle = get_member_song_cycle(self.member)
		if index >= len(song_cycle):
			await interaction.response.send_message('❌ That song is no longer in your cycle. Run `/set-cycle-duration` again.', ephemeral=True)
			return
		await interaction.response.send_modal(CycleDurationModal(self.member, index, song_cycle[index]))

class CycleDurationView(discord.ui.View):
	def __init__(self, interaction: discord.Interaction, member: discord.Member, song_cycle: list):
		super().__init__(timeout=120)
		self.interaction = interaction
		self.member = member
		self.add_item(CycleSongSelect(member, song_cycle))

	async def interaction_check(self, interaction: discord.Interaction):
		if interaction.user.id != self.member.id:
			await interaction.response.send_message('❌ This menu is not yours.', ephemeral=True)
			return False
		return True

	async def on_timeout(self):
		for item in self.children:
			item.disabled = True
		try:
			await self.interaction.edit_original_response(view=self)
		except discord.HTTPException:
			pass

@bot.tree.command(
	name="set-cycle-duration",
	description="Change the duration of one song in the user's theme song cycle."
)
@discord.app_commands.checks.cooldown(1, 60, key=lambda i: (i.guild_id, i.user.id))
async def set_cycle_duration_command(interaction: discord.Interaction):
	print(f'set_cycle_duration triggered with user: {interaction.user.name}')
	song_cycle = get_member_song_cycle(interaction.user)
	if not song_cycle:
		await interaction.response.send_message('❌ Your cycle is empty. Use `/add-to-cycle` to add songs.', ephemeral=True)
		return

	prefix = ''
	if len(song_cycle) > max_select_options:
		prefix = f'⚠️ Showing the first {str(max_select_options)} of {str(len(song_cycle))} songs (Discord menu limit).\n'

	view = CycleDurationView(interaction, interaction.user, song_cycle)
	await interaction.response.send_message(f'{prefix}🔁 Pick a song to change its duration:', view=view, ephemeral=True)

@bot.tree.command(
	name="set-duration",
	description="Change user's theme song duration",
)
@discord.app_commands.checks.cooldown(1, 60, key=lambda i: (i.guild_id, i.user.id))
async def change_song_duration(interaction: discord.Interaction, theme_song_duration: float):
	print(f'change_song_duration triggered. Changing {interaction.user.name}\'s song duration to {str(theme_song_duration)}')
	if float(theme_song_duration) < min_theme_song_duration or float(theme_song_duration) > max_theme_song_duration:
		await interaction.response.send_message(f'💢 Your song duration must be between {str(min_theme_song_duration)} and {str(max_theme_song_duration)}.', ephemeral=True)
	else:
		updated_cycle_songs = set_cycle_durations(interaction.user, theme_song_duration)
		if set_member_song_duration(interaction.user, theme_song_duration) or updated_cycle_songs:
			message = f'✅ Your theme song duration is now {str(theme_song_duration)} seconds.'
			if updated_cycle_songs:
				message += f'\n🔁 Also applied to all {str(updated_cycle_songs)} songs in your cycle.'
			await interaction.response.send_message(message, ephemeral=True)
		else:
			await interaction.response.send_message('❌ Duration not set. Cannot set a duration without a theme song.', ephemeral=True)

@bot.tree.command(
	name="set-outro-duration",
	description="Change user's outro duration",
)
@discord.app_commands.checks.cooldown(1, 60, key=lambda i: (i.guild_id, i.user.id))
async def change_outro_duration(interaction: discord.Interaction, outro_duration: float):
	print(f'change_outro_duration triggered. Changing {interaction.user.name}\'s song duration to {str(outro_duration)}')
	if float(outro_duration) < min_theme_song_duration or float(outro_duration) > max_theme_song_duration:
		await interaction.response.send_message(f'💢 Your outro duration must be between {str(min_theme_song_duration)} and {str(max_theme_song_duration)}.', ephemeral=True)
	else:
		if set_outro_duration(interaction.user, outro_duration):
			await interaction.response.send_message(f'✅ Your outro duration is now {str(outro_duration)} seconds.', ephemeral=True)
		else:
			await interaction.response.send_message('❌ Duration not set. Cannot set a duration without an outro.', ephemeral=True)

@bot.tree.command(
	name="outro",
	description="Trigger outro song and disconnect user."
)
@discord.app_commands.checks.cooldown(1, 60, key=lambda i: (i.guild_id, i.user.id))
async def outro(interaction: discord.Interaction):
	print(f'Outro for {interaction.user.name}')
	url = get_member_outro_song(interaction.user)
	if url is not None:
		await interaction.response.send_message(f'👋 See ya!\n🎵 Playing {str(url)}', ephemeral=True)
		await play(interaction.user, url, get_member_outro_duration(interaction.user))
		await interaction.user.move_to(None)
	else:
		await interaction.response.send_message('❌ Outro song not set. Please use `/set-outro` before running this.', ephemeral=True)

# Delete author's theme song
@bot.tree.command(
	name="delete",
	description="Delete user's theme song",
)
@discord.app_commands.checks.cooldown(1, 60, key=lambda i: (i.guild_id, i.user.id))
async def delete_theme(interaction: discord.Interaction):
	print(f'delete_theme triggered with user {interaction.user.name}')
	await interaction.response.send_message('❎ Your theme song has been deleted.', ephemeral=True)
	delete_member_theme_song(interaction.user)

# -------------------------------------------
# Command scope
# -------------------------------------------
# Every command needs a guild: playback joins a voice channel, member lookup needs a
# member list, and the cooldowns key on guild_id (which is None in a DM, so every DM
# caller would share one bucket). Hide them from DMs rather than fail there.
# Applied after the definitions above so it covers any command added later.
for command in bot.tree.get_commands():
	command.guild_only = True

# -------------------------------------------
# Error Handling
# -------------------------------------------
# Handles all command errors
@bot.tree.error
async def on_command_error(interaction: discord.Interaction, error: discord.app_commands.AppCommandError):
	# If command on cooldown, respond to interaction with cooldown error information
	if isinstance(error, discord.app_commands.CommandOnCooldown):
		await interaction.response.send_message(str(error), ephemeral=True)

# Run bot using secret token
if __name__ == '__main__':
	bot.run(os.environ.get('DISCORD_TOKEN'), reconnect=True)
