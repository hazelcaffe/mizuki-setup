#!/usr/bin/env python3
import asyncio, json, os, time
import discord

TOKEN_PATH = "/root/.discord-token"
STATE_DIR = "/var/lib/mizuki-discord"
EVENTS = os.path.join(STATE_DIR, "events.jsonl")
OUTBOX = os.path.join(STATE_DIR, "outbox.jsonl")
SENT = os.path.join(STATE_DIR, "sent.jsonl")
IDENTITY = os.path.join(STATE_DIR, "identity.json")
RULES = os.path.join(STATE_DIR, "rules.json")
OWN_MSGS = os.path.join(STATE_DIR, "own_messages.json")
CONFIG = os.path.join(STATE_DIR, "config.json")

def load_owner_id():
    """Owner Discord user ID from config.json: {"owner_id": 123456789012345678}"""
    with open(CONFIG) as f:
        return int(json.load(f)["owner_id"])

OWNER_ID = load_owner_id()

def log(*a):
    print(time.strftime("%Y-%m-%dT%H:%M:%S"), *a, flush=True)

def append(path, obj):
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(path, "a") as f:
        f.write(json.dumps(obj) + "\n")

class Client(discord.Client):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._watcher_started = False
        self._typing_tasks = {}
        self._rules = {}
        self._rules_mtime = 0
        self._own_msg_ids = set()
        try:
            with open(OWN_MSGS) as f:
                self._own_msg_ids = set(json.load(f))
        except Exception:
            pass

    def channel_rules(self, channel_id):
        try:
            mtime = os.path.getmtime(RULES)
            if mtime != self._rules_mtime:
                with open(RULES) as f:
                    self._rules = json.load(f)
                self._rules_mtime = mtime
                log("rules reloaded")
        except Exception:
            pass
        return self._rules.get("channels", {}).get(str(channel_id), {})

    async def on_ready(self):
        log("ready as", self.user, self.user.id)
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(IDENTITY, "w") as f:
            json.dump({"id": str(self.user.id), "username": self.user.name}, f)
        if not self._watcher_started:
            self._watcher_started = True
            self.loop.create_task(self.outbox_watcher())

    def _start_typing(self, channel):
        task = self._typing_tasks.pop(channel.id, None)
        if task:
            task.cancel()
        self._typing_tasks[channel.id] = self.loop.create_task(self._typing_loop(channel))

    def _stop_typing(self, channel_id):
        task = self._typing_tasks.pop(channel_id, None)
        if task:
            task.cancel()

    async def _typing_loop(self, channel):
        try:
            async with channel.typing():
                await asyncio.sleep(80)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log("typing failed:", repr(e))

    async def _react(self, message):
        try:
            await message.add_reaction("\U0001F440")
        except Exception as e:
            log("reaction failed:", repr(e))

    def _remember_own(self, message_id):
        self._own_msg_ids.add(str(message_id))
        if len(self._own_msg_ids) > 500:
            self._own_msg_ids = set(sorted(self._own_msg_ids)[-500:])
        try:
            os.makedirs(STATE_DIR, exist_ok=True)
            with open(OWN_MSGS, "w") as f:
                json.dump(sorted(self._own_msg_ids), f)
        except Exception:
            pass

    def _base(self, message):
        ref = getattr(message, "reference", None)
        reply_to_id = str(ref.message_id) if ref and ref.message_id else None
        return {
            "ts": time.time(),
            "channel_id": str(message.channel.id),
            "guild_id": str(message.guild.id) if message.guild else None,
            "author_id": str(message.author.id),
            "author_name": message.author.name,
            "message_id": str(message.id),
            "content": message.content,
            "reply_to_id": reply_to_id,
            "replied_to_me": bool(reply_to_id and reply_to_id in self._own_msg_ids),
            "attachments": [{"filename": a.filename, "url": a.url, "content_type": a.content_type} for a in message.attachments],
            "embeds": [{
                "type": e.type, "url": e.url, "title": e.title, "description": e.description,
                "image_url": e.image.url if e.image else None,
                "thumbnail_url": e.thumbnail.url if e.thumbnail else None,
                "video_url": e.video.url if e.video else None,
            } for e in message.embeds],
            "_message_obj": message,
        }

    async def _queue(self, base, ev_type):
        message = base.pop("_message_obj", None)
        base["type"] = ev_type
        if message is not None and (message.attachments or message.embeds):
            attach_dir = os.path.join(STATE_DIR, "attachments")
            os.makedirs(attach_dir, exist_ok=True)
            for i, a in enumerate(message.attachments):
                try:
                    if a.size and a.size > 25 * 1024 * 1024:
                        continue
                    dest = os.path.join(attach_dir, f"{message.id}-{a.filename}")
                    await a.save(dest)
                    base["attachments"][i]["local_path"] = dest
                except Exception as e:
                    log("attachment download failed:", repr(e))
            for i, e in enumerate(message.embeds):
                media_url = None
                if e.video and e.video.url:
                    media_url = e.video.url
                elif e.image and e.image.url:
                    media_url = e.image.url
                elif e.thumbnail and e.thumbnail.url:
                    media_url = e.thumbnail.url
                if media_url:
                    try:
                        import urllib.request
                        ext = ".mp4" if e.video and e.video.url else ".img"
                        dest = os.path.join(attach_dir, f"{message.id}-embed{i}{ext}")
                        req = urllib.request.Request(media_url, headers={"User-Agent": "Mozilla/5.0"})
                        data = await asyncio.to_thread(lambda: urllib.request.urlopen(req, timeout=20).read(25 * 1024 * 1024))
                        with open(dest, "wb") as f:
                            f.write(data)
                        base["embeds"][i]["local_path"] = dest
                    except Exception as ex:
                        log("embed download failed:", repr(ex))
        append(EVENTS, base)

    async def on_message(self, message):
        if self.user and message.author.id == self.user.id:
            self._remember_own(message.id)
            return
        base = self._base(message)
        is_owner = message.author.id == OWNER_ID
        mentioned = self.user in message.mentions
        accept_all = bool(self.channel_rules(message.channel.id).get("accept_all"))

        if message.guild is None:
            is_group_dm = str(getattr(message.channel, "type", "")) == "group" or message.channel.__class__.__name__ == "GroupChannel"
            if not is_group_dm:
                # 1:1 DM: owner only.
                if is_owner:
                    await self._queue(base, "dm")
                    log("queued dm from owner")
                    self._start_typing(message.channel)
                    self.loop.create_task(self._react(message))
                else:
                    log("ignored dm from", message.author.id)
                return
            # Group DM.
            if is_owner and mentioned:
                await self._queue(base, "mention")
                log("queued group dm ping from owner")
                self._start_typing(message.channel)
                self.loop.create_task(self._react(message))
            elif accept_all:
                await self._queue(base, "channel_msg")
                log("queued group dm msg (accept_all) from", message.author.id)
                if mentioned:
                    self._start_typing(message.channel)
                    self.loop.create_task(self._react(message))
            # else: ignore, group DMs are ping-only by default
            return

        # Guild channel.
        if mentioned and is_owner:
            await self._queue(base, "mention")
            log("queued mention from owner")
            self._start_typing(message.channel)
            self.loop.create_task(self._react(message))
        elif accept_all:
            await self._queue(base, "channel_msg")
            log("queued guild msg (accept_all) from", message.author.id)
            if mentioned:
                self._start_typing(message.channel)
                self.loop.create_task(self._react(message))
        elif mentioned:
            await self._queue(base, "mention_other")
            log("queued mention from other", message.author.id)

    async def on_message_edit(self, before, after):
        if self.user and after.author.id == self.user.id:
            return
        if before.content == after.content:
            return
        is_owner = after.author.id == OWNER_ID
        mentioned = self.user in after.mentions
        accept_all = bool(self.channel_rules(after.channel.id).get("accept_all"))
        is_group_dm = after.guild is None and (str(getattr(after.channel, "type", "")) == "group" or after.channel.__class__.__name__ == "GroupChannel")
        is_1on1 = after.guild is None and not is_group_dm
        if is_owner and (is_1on1 or mentioned or accept_all):
            ev = self._base(after)
            ev["before_content"] = before.content
            await self._queue(ev, "edit")
            log("queued edit from owner")
        elif accept_all and mentioned:
            ev = self._base(after)
            ev["before_content"] = before.content
            await self._queue(ev, "edit")
            log("queued edit (accept_all ping) from", after.author.id)

    async def on_raw_reaction_add(self, payload):
        if self.user and payload.user_id == self.user.id:
            return
        accept_all = bool(self.channel_rules(payload.channel_id).get("accept_all"))
        is_owner = payload.user_id == OWNER_ID
        if not accept_all and not is_owner:
            return
        try:
            channel = self.get_channel(payload.channel_id) or await self.fetch_channel(payload.channel_id)
            message = await channel.fetch_message(payload.message_id)
        except Exception as e:
            log("reaction fetch failed:", repr(e))
            return
        append(EVENTS, {
            "ts": time.time(), "type": "reaction",
            "channel_id": str(payload.channel_id),
            "guild_id": str(payload.guild_id) if payload.guild_id else None,
            "message_id": str(payload.message_id),
            "emoji": str(payload.emoji),
            "user_id": str(payload.user_id),
            "user_name": payload.member.name if payload.member else None,
            "message_author_id": str(message.author.id),
            "message_author_name": message.author.name,
            "message_content": message.content,
            "reactions": [{"emoji": str(r.emoji), "count": r.count, "me": r.me} for r in message.reactions],
            "attachments": [{"filename": a.filename, "url": a.url, "content_type": a.content_type} for a in message.attachments],
        })
        log("queued reaction", payload.emoji, "in", payload.channel_id)

    async def outbox_watcher(self):
        offset = os.path.getsize(OUTBOX) if os.path.exists(OUTBOX) else 0
        while True:
            await asyncio.sleep(0.5)
            try:
                if not os.path.exists(OUTBOX):
                    continue
                size = os.path.getsize(OUTBOX)
                if size < offset:
                    offset = 0
                if size == offset:
                    continue
                with open(OUTBOX) as f:
                    f.seek(offset)
                    lines = f.readlines()
                    offset = f.tell()
                for line in lines:
                    line = line.strip()
                    if not line:
                        continue
                    req = json.loads(line)
                    if req.get("action") == "react":
                        try:
                            channel = self.get_channel(int(req["channel_id"])) or await self.fetch_channel(int(req["channel_id"]))
                            message = await channel.fetch_message(int(req["message_id"]))
                            await message.add_reaction(req["emoji"])
                            append(SENT, {"ts": time.time(), "ok": True, "action": "react", "message_id": req["message_id"], "emoji": req["emoji"]})
                            log("reacted", req["emoji"], "to", req["message_id"])
                        except Exception as e:
                            append(SENT, {"ts": time.time(), "ok": False, "action": "react", "error": repr(e)})
                            log("react failed:", repr(e))
                        continue
                    if req.get("fetch_attachment"):
                        try:
                            channel = self.get_channel(int(req["channel_id"])) or await self.fetch_channel(int(req["channel_id"]))
                            message = await channel.fetch_message(int(req["fetch_attachment"]))
                            saved = []
                            for a in message.attachments:
                                dest = os.path.join(STATE_DIR, req.get("save_as") or a.filename)
                                await a.save(dest)
                                saved.append(dest)
                            append(SENT, {"ts": time.time(), "ok": True, "fetch_attachment": req["fetch_attachment"], "saved": saved})
                            log("fetched attachments", saved)
                        except Exception as e:
                            append(SENT, {"ts": time.time(), "ok": False, "fetch_attachment": req.get("fetch_attachment"), "error": repr(e)})
                            log("fetch attachment failed:", repr(e))
                        continue
                    try:
                        channel = self.get_channel(int(req["channel_id"])) or await self.fetch_channel(int(req["channel_id"]))
                        reference = None
                        if req.get("reply_to"):
                            reference = discord.MessageReference(message_id=int(req["reply_to"]), channel_id=int(req["channel_id"]))
                        send_kwargs = {"reference": reference}
                        if req.get("file"):
                            send_kwargs["file"] = discord.File(req["file"])
                        msg = await channel.send(req.get("content") or None, **send_kwargs)
                        self._remember_own(msg.id)
                        if req.get("react_self"):
                            try:
                                await msg.add_reaction(req["react_self"])
                            except Exception as e:
                                log("self reaction failed:", repr(e))
                        self._stop_typing(int(req["channel_id"]))
                        append(SENT, {"ts": time.time(), "ok": True, "message_id": str(msg.id), "channel_id": req["channel_id"]})
                        log("sent message", msg.id)
                    except Exception as e:
                        append(SENT, {"ts": time.time(), "ok": False, "error": repr(e), "channel_id": req.get("channel_id")})
                        log("send failed:", repr(e))
            except Exception as e:
                log("outbox watcher error:", repr(e))

if __name__ == "__main__":
    token = open(TOKEN_PATH).read().strip()
    Client().run(token)
