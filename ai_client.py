import base64
import json
import logging
import os
import re
import time
import uuid
import aiohttp
try:
    from Crypto.Cipher import AES
    from Crypto.Util.Padding import pad, unpad
except ImportError: # Allows health/paper/scanner imports to start with AI disabled.
    AES = None
    pad = unpad = None
import config
logger = logging.getLogger("ai_client")
ONLINE_MODELS = {"Gemini 4 Hydrogen"} if config.AI_WEB_SEARCH else set()
_DATA_IMG_RE = re.compile(r"data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=]+")
_IMG_URL_RE = re.compile(r"""https?://[^\s"'<>]+\.(?:png|jpe?g|webp|gif)(?:\?[^\s"'<>]*)?""", re.IGNORECASE)
def encrypt_payload(payload_dict: dict) -> dict:
    if AES is None or pad is None:
        raise RuntimeError("pycryptodome is required when the encrypted AI client is enabled")
    key = base64.b64decode(config.AI_MASTER_KEY_B64)
    iv = os.urandom(16)
    padded = pad(json.dumps(payload_dict).encode("utf-8"), AES.block_size)
    ciphertext = AES.new(key, AES.MODE_CBC, iv).encrypt(padded)
    return {
        "encryptedBody": base64.b64encode(iv + ciphertext).decode("utf-8")
    }
def decrypt_response_chunk(encrypted_base64: str) -> str:
    try:
        if AES is None or unpad is None:
            return ""
        cleaned = str(encrypted_base64 or "").strip().strip('"')
        if not cleaned:
            return ""
        key = base64.b64decode(config.AI_MASTER_KEY_B64)
        raw_data = base64.b64decode(cleaned)
        if len(raw_data) < 32 or len(raw_data) % AES.block_size != 0:
            return ""
        decrypted = AES.new(
            key,
            AES.MODE_CBC,
            raw_data[:16],
        ).decrypt(raw_data[16:])
        return unpad(decrypted, AES.block_size).decode("utf-8")
    except Exception:
        return ""
def _collect_images_from_obj(obj, out: list[str]) -> None:
    """Recursively collects image URLs or data URIs from provider JSON responses."""
    if isinstance(obj, str):
        s = obj.strip()
        if s.startswith("data:image/"):
            if s not in out:
                out.append(s)
        else:
            for m in _DATA_IMG_RE.findall(s):
                if m not in out:
                    out.append(m)
            for m in _IMG_URL_RE.findall(s):
                if m not in out:
                    out.append(m)
        return
    if isinstance(obj, list):
        for item in obj:
            _collect_images_from_obj(item, out)
        return
    if not isinstance(obj, dict):
        return
    for enc_key in ("encryptedBody", "encryptedData", "payload"):
        if enc_key in obj and isinstance(obj[enc_key], str):
            decrypted = decrypt_response_chunk(obj[enc_key])
            if decrypted:
                try:
                    _collect_images_from_obj(json.loads(decrypted), out)
                except Exception:
                    _collect_images_from_obj(decrypted, out)
    # Inline base64 data (Gemini / Vertex / OpenAI style)
    inline = obj.get("inlineData") or obj.get("inline_data")
    if isinstance(inline, dict) and inline.get("data"):
        mime = str(inline.get("mimeType") or inline.get("mime_type") or "image/jpeg")
        uri = f"data:{mime};base64,{inline['data']}"
        if uri not in out:
            out.append(uri)
    b64_val = obj.get("b64_json") or obj.get("image_base64") or obj.get("base64")
    if isinstance(b64_val, str) and len(b64_val) > 100:
        if b64_val.startswith("data:image/"):
            uri = b64_val
        else:
            fmt = str(obj.get("output_format") or obj.get("format") or "jpeg").lower()
            mime = "image/png" if fmt == "png" else ("image/webp" if fmt == "webp" else "image/jpeg")
            uri = f"data:{mime};base64,{b64_val}"
        if uri not in out:
            out.append(uri)
    for key in ("image_url", "imageUrl", "signed_url", "download_url", "url"):
        val = obj.get(key)
        if isinstance(val, str) and (val.startswith("http://") or val.startswith("https://") or val.startswith("data:image/")):
            if val not in out:
                out.append(val)
        elif isinstance(val, dict) and isinstance(val.get("url"), str):
            if val["url"] not in out:
                out.append(val["url"])
    for key in ("images", "image_urls", "generated_images", "artifacts", "candidates", "choices", "parts", "content", "data", "result", "message", "delta"):
        if key in obj:
            _collect_images_from_obj(obj[key], out)
def _extract_parts_from_obj(obj) -> tuple[str, str]:
    """Return (answer_text, thought_text) from common AI provider response formats."""
    if isinstance(obj, str):
        return obj.strip(), ""
    if isinstance(obj, list):
        ans_parts = []
        th_parts = []
        for item in obj:
            a, t = _extract_parts_from_obj(item)
            if a:
                ans_parts.append(a)
            if t:
                th_parts.append(t)
        return "".join(ans_parts).strip(), "".join(th_parts).strip()
    if not isinstance(obj, dict):
        return "", ""
    for enc_key in ("encryptedBody", "encryptedData", "payload"):
        if enc_key in obj and isinstance(obj[enc_key], str):
            decrypted = decrypt_response_chunk(obj[enc_key])
            if decrypted:
                try:
                    return _extract_parts_from_obj(json.loads(decrypted))
                except Exception:
                    return decrypted.strip(), ""
    candidates = obj.get("candidates")
    if isinstance(candidates, list):
        candidate_texts = []
        thought_texts = []
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            content = candidate.get("content") or {}
            parts = content.get("parts") or [] if isinstance(content, dict) else []
            if isinstance(parts, list):
                for part in parts:
                    if isinstance(part, dict):
                        text_value = part.get("text")
                        if isinstance(text_value, str) and text_value.strip():
                            if part.get("thought"):
                                thought_texts.append(text_value)
                            else:
                                candidate_texts.append(text_value)
        if candidate_texts or thought_texts:
            return "".join(candidate_texts).strip(), "".join(thought_texts).strip()
    choices = obj.get("choices")
    if isinstance(choices, list) and choices:
        choice = choices[0]
        if isinstance(choice, dict):
            delta = choice.get("delta") or {}
            if isinstance(delta, dict):
                t_val = delta.get("reasoning_content") or delta.get("thought") or ""
                c_val = delta.get("content") or ""
                if (isinstance(c_val, str) and c_val.strip()) or (isinstance(t_val, str) and t_val.strip()):
                    return str(c_val).strip(), str(t_val).strip()
            message = choice.get("message") or {}
            if isinstance(message, dict):
                t_val = message.get("reasoning_content") or message.get("thought") or ""
                content = message.get("content")
                if isinstance(content, str) and content.strip():
                    return content.strip(), str(t_val).strip()
                if isinstance(content, list):
                    a, t = _extract_parts_from_obj(content)
                    if a or t:
                        return a, (str(t_val).strip() or t)
    thought_direct = ""
    for tkey in ("thinking", "thought", "reasoning", "thoughts"):
        tv = obj.get(tkey)
        if isinstance(tv, str) and tv.strip():
            thought_direct = tv.strip()
            break
    for key in (
        "content",
        "response",
        "answer",
        "text",
        "message",
        "output",
        "reply",
    ):
        value = obj.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip(), thought_direct
        if isinstance(value, (dict, list)):
            a, t = _extract_parts_from_obj(value)
            if a or t:
                return a, (t or thought_direct)
    for key in ("data", "result"):
        if key in obj:
            a, t = _extract_parts_from_obj(obj[key])
            if a or t:
                return a, (t or thought_direct)
    return "", thought_direct
def _extract_text_from_obj(obj) -> str:
    """Extract assistant text from common AI provider response formats."""
    ans, thought = _extract_parts_from_obj(obj)
    return ans or thought
def parse_ai_raw_full(raw_body: str) -> tuple[str, str, list[str]]:
    """Parse JSON, SSE, or encrypted response bodies into (answer, thoughts, images)."""
    if not raw_body or not raw_body.strip():
        return "", "", []
    ans_parts: list[str] = []
    th_parts: list[str] = []
    images: list[str] = []
    # The verified completions flow emits JPEG/PNG bytes as consecutive
    # image_data:<base64> lines between image_start and image_end markers.
    chunk_parts: list[str] = []
    collecting_image = False
    for raw_line in raw_body.splitlines():
        marker = raw_line.strip()
        if marker == "image_start":
            collecting_image = True
            chunk_parts = []
            continue
        if collecting_image and marker.startswith("image_data:"):
            part = marker.split(":", 1)[1].strip()
            if part:
                chunk_parts.append(part)
            continue
        if collecting_image and marker == "image_end":
            encoded = "".join(chunk_parts)
            try:
                decoded_prefix = base64.b64decode(encoded[:128] + ("=" * (-len(encoded[:128]) % 4)))
                mime = "image/png" if decoded_prefix.startswith(b"\x89PNG") else ("image/webp" if decoded_prefix.startswith(b"RIFF") else "image/jpeg")
                if len(encoded) > 100:
                    images.append(f"data:{mime};base64,{encoded}")
            except Exception:
                pass
            collecting_image = False
            chunk_parts = []
            continue
    for raw_line in raw_body.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("data:"):
            line = line[5:].strip()
        if not line or line == "[DONE]":
            continue
        try:
            obj = json.loads(line)
            a, t = _extract_parts_from_obj(obj)
            _collect_images_from_obj(obj, images)
            if a:
                ans_parts.append(a)
            if t:
                th_parts.append(t)
        except Exception:
            decrypted = decrypt_response_chunk(line)
            if decrypted:
                try:
                    dec_obj = json.loads(decrypted)
                    a, t = _extract_parts_from_obj(dec_obj)
                    _collect_images_from_obj(dec_obj, images)
                    if a or t:
                        if a:
                            ans_parts.append(a)
                        if t:
                            th_parts.append(t)
                    else:
                        ans_parts.append(decrypted)
                except Exception:
                    _collect_images_from_obj(decrypted, images)
                    ans_parts.append(decrypted)
    combined_ans = "".join(ans_parts).strip()
    combined_th = "".join(th_parts).strip()
    if combined_ans or combined_th or images:
        return combined_ans, combined_th, images
    try:
        obj = json.loads(raw_body)
        a, t = _extract_parts_from_obj(obj)
        _collect_images_from_obj(obj, images)
        if a or t or images:
            return a.strip(), t.strip(), images
    except Exception:
        pass
    decrypted = decrypt_response_chunk(raw_body)
    if decrypted:
        try:
            dec_obj = json.loads(decrypted)
            a, t = _extract_parts_from_obj(dec_obj)
            _collect_images_from_obj(dec_obj, images)
            if a or t or images:
                return a.strip(), t.strip(), images
            return decrypted.strip(), "", images
        except Exception:
            _collect_images_from_obj(decrypted, images)
            return decrypted.strip(), "", images
    return "", "", []
def parse_ai_raw_parts(raw_body: str) -> tuple[str, str]:
    """Parse JSON, SSE, or encrypted response bodies into (answer, thoughts)."""
    ans, thought, _ = parse_ai_raw_full(raw_body)
    return ans, thought
def parse_ai_raw_text(raw_body: str) -> str:
    """Parse JSON, SSE, or encrypted response bodies."""
    ans, thought, _ = parse_ai_raw_full(raw_body)
    return ans or thought
class AsyncAIClient:
    def __init__(self):
        self.model = config.AI_MODEL
        self.chat_id = f"UID_{uuid.uuid4().hex[:8]}"
        self.session_id = str(uuid.uuid4())
        self._session: aiohttp.ClientSession | None = None
    @property
    def is_configured(self) -> bool:
        return bool(
            config.AI_ANALYSIS_ENABLED
            and config.AI_MASTER_KEY_B64
            and config.AI_BEARER_TOKEN
            and config.AI_API_URL
            and config.AI_UGDN_ID
            and config.AI_USER_ID
        )
    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session
    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()
    def _build_payload(
        self,
        prompt: str,
        message_id: str,
        current_time_ms: int,
        max_tokens: int,
        temperature: float,
        use_web_search: bool,
        stream: bool,
        model_override: str | None = None,
        thinking_enabled: bool = False,
        thinking_level: str = "medium",
        research_level: str = "standard",
        messages_override: list[dict] | None = None,
        chat_id_override: str | None = None,
        session_id_override: str | None = None,
        session_type: str = "CHAT",
        image_options: dict | None = None,
        image_inputs: list | None = None,
        image_edit: bool = False,
    ) -> dict:
        ts_str = f"{time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(current_time_ms / 1000))}.{current_time_ms % 1000:03d}Z"
        mode = str(session_type or "CHAT").upper().strip()
        if messages_override and mode != "IMAGE_GENERATION":
            formatted_msgs = []
            for idx, m in enumerate(messages_override[-20:]):
                role = "assistant" if str(m.get("role", "")).lower() in ("assistant", "model") else "user"
                content = str(m.get("content", "")).strip()
                if not content:
                    continue
                formatted_msgs.append({
                    "role": role,
                    "content": content,
                    "id": str(m.get("id") or f"py_{current_time_ms}_{idx}"),
                    "timestamp": str(m.get("timestamp") or ts_str),
                })
        else:
            formatted_msgs = [
                {
                    "role": "user",
                    "content": prompt,
                    "id": message_id,
                    "timestamp": ts_str,
                }
            ]
        if mode == "IMAGE_GENERATION":
            opts = image_options if isinstance(image_options, dict) else {}
            return {
                "ugdn_id": config.AI_UGDN_ID,
                "user_id": config.AI_USER_ID,
                "chat_id": chat_id_override or self.chat_id,
                "message_id": message_id,
                "session_id": session_id_override or self.session_id,
                "tool_ids": [],
                "is_doc_upload": False,
                "features": {},
                "variables": {},
                "model": (model_override or getattr(config, "AI_IMAGE_MODEL", "Nano Banana Pro")).strip(),
                "messages": formatted_msgs,
                "isEdit": "True" if image_edit else "False",
                "editMessageId": "",
                "stream": bool(stream),
                "query": prompt,
                "role_name": "",
                "role_flag": "False",
                "params": {},
                "files": None,
                "web_search": False,
                "session_type": "IMAGE_GENERATION",
                "image_inputs": list(image_inputs) if isinstance(image_inputs, list) else [],
                "image_edit": bool(image_edit),
                "image_options": {
                    "aspect_ratio": str(opts.get("aspect_ratio") or "1:1"),
                    "style": str(opts.get("style") or "realistic"),
                    "resolution": str(opts.get("resolution") or "2K"),
                    "output_format": str(opts.get("output_format") or "jpg"),
                },
                "thinking_enabled": False,
                "user_info": {"country": "India"},
            }
        is_deep = mode == "DEEP_RESEARCH"
        effective_thinking = True if is_deep else bool(thinking_enabled)
        effective_web = True if is_deep else bool(use_web_search)
        level = str(thinking_level or "medium").lower()
        budget_map = {"low": 1024, "medium": int(config.AI_THINKING_BUDGET), "high": 4096}
        thinking_budget = budget_map.get(level, int(config.AI_THINKING_BUDGET)) if effective_thinking else 0
        return {
            "ugdn_id": config.AI_UGDN_ID,
            "user_id": config.AI_USER_ID,
            "chat_id": chat_id_override or self.chat_id,
            "message_id": message_id,
            "session_id": session_id_override or self.session_id,
            "tool_ids": [],
            "is_doc_upload": False if is_deep else "False",
            "features": {"deep_research": True} if is_deep else {},
            "variables": {},
            "model": (model_override or self.model).strip(),
            "messages": formatted_msgs,
            "isEdit": "False",
            "editMessageId": "",
            "stream": bool(stream),
            "query": prompt,
            "role_name": "",
            "role_flag": "False",
            "params": {
                "max_tokens": max_tokens,
                "temperature": temperature,
                "thinking": {"thinking_budget": thinking_budget},
            },
            "files": None,
            "web_search": effective_web,
            "session_type": "DEEP_RESEARCH" if is_deep else "CHAT",
            "thinking_enabled": effective_thinking,
            "thinking_level": level if effective_thinking else "off",
            "research_level": str(research_level or "standard").lower() if is_deep else "off",
            "user_info": {"country": "India"},
        }
    async def ask(
        self,
        prompt: str,
        max_tokens: int = 1200,
        temperature: float = 0.1,
        timeout_sec: float | None = None,
        web_search_override: bool | None = None,
    ) -> str:
        if not self.is_configured:
            logger.error("AI client is not configured")
            return ""
        current_time_ms = int(time.time() * 1000)
        message_id = f"py_{current_time_ms}"
        use_web_search = (
            self.model in ONLINE_MODELS
            if web_search_override is None
            else web_search_override
        )
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {config.AI_BEARER_TOKEN}",
        }
        session = await self._get_session()
        timeout_value = (
            timeout_sec
            if timeout_sec is not None
            else config.AI_TIMEOUT_SECONDS
        )
        for stream_flag in (False, True):
            raw_payload = self._build_payload(
                prompt=prompt,
                message_id=message_id,
                current_time_ms=current_time_ms,
                max_tokens=max_tokens,
                temperature=temperature,
                use_web_search=use_web_search,
                stream=stream_flag,
            )
            async with session.post(
                config.AI_API_URL,
                json=encrypt_payload(raw_payload),
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=timeout_value),
            ) as response:
                raw_body = await response.text()
                if response.status >= 400:
                    logger.error(
                        "AI upstream returned HTTP %s; response preview: %s",
                        response.status,
                        raw_body[:500],
                    )
                    raise RuntimeError(
                        f"AI HTTP {response.status}: {raw_body[:180]}"
                    )
                reply = parse_ai_raw_text(raw_body)
                if reply:
                    return reply
                logger.warning(
                    "AI returned no extractable text (stream=%s). "
                    "HTTP status=%s, response preview=%s",
                    stream_flag,
                    response.status,
                    raw_body[:1500],
                )
        return ""
    async def chat(
        self,
        messages: list[dict],
        model: str | None = None,
        thinking_enabled: bool = False,
        thinking_level: str = "medium",
        web_search: bool = False,
        research_level: str = "standard",
        max_tokens: int = 2500,
        temperature: float = 0.4,
        chat_id: str | None = None,
        session_id: str | None = None,
        session_type: str = "CHAT",
        image_options: dict | None = None,
        image_inputs: list | None = None,
        image_edit: bool = False,
    ) -> dict:
        """Multi-turn chat helper for /ai web interface supporting CHAT, IMAGE_GENERATION, and
DEEP_RESEARCH."""
        if not self.is_configured:
            return {
                "ok": False,
                "error": "AI client is not configured. Check AI_API_URL, AI_BEARER_TOKEN,AI_MASTER_KEY_B64, AI_UGDN_ID, and AI_USER_ID.",
            }
        allowed = list(
            getattr(
                config,
                "AI_CHAT_MODELS",
                [
                    "Gemini 4 Hydrogen",
                    "Gemini 4 Argon",
                    "Gemini 3.1 Pro",
                    "GPT 6.2 Astra",
                    "Opus 5.5 Fast",
                    "Claude Sonnet 5.5",
                    "Grok 4.7",
                    "Kimi K3.1 Pro",
                    "Nano Banana Pro",
                ],
            )
        )
        mode = str(session_type or "CHAT").upper().strip()
        if mode not in ("CHAT", "IMAGE_GENERATION", "DEEP_RESEARCH"):
            mode = "CHAT"
        image_model = getattr(config, "AI_IMAGE_MODEL", "Nano Banana Pro")
        if mode == "IMAGE_GENERATION" or (model and model.strip() == image_model):
            mode = "IMAGE_GENERATION"
            chosen_model = image_model
        else:
            chosen_model = model if model in allowed else (self.model or allowed[0])
        thinking_level = str(thinking_level or "medium").lower()
        if thinking_level not in {"low", "medium", "high"}:
            thinking_level = "medium"
        research_level = str(research_level or "standard").lower()
        if research_level not in {"quick", "standard", "deep"}:
            research_level = "standard"
        if bool(web_search) and chosen_model not in set(getattr(config, "AI_WEB_SEARCH_MODELS", [])) and mode != "DEEP_RESEARCH":
            return {"ok": False, "error": f"Web Search is not enabled for {chosen_model}."}
        if bool(thinking_enabled) and chosen_model not in set(getattr(config, "AI_THINKING_MODELS", [])) and mode != "DEEP_RESEARCH":
            return {"ok": False, "error": f"Thinking is not enabled for {chosen_model}."}
        if mode == "DEEP_RESEARCH" and chosen_model not in set(getattr(config, "AI_DEEP_RESEARCH_MODELS", [])):
            return {"ok": False, "error": f"Deep Research is not enabled for {chosen_model}."}
        latest_query = ""
        for m in reversed(messages or []):
            if str(m.get("role", "")).lower() == "user" and str(m.get("content", "")).strip():
                latest_query = str(m.get("content", "")).strip()
                break
        if not latest_query:
            return {"ok": False, "error": "Please enter a message."}
        current_time_ms = int(time.time() * 1000)
        message_id = f"{uuid.uuid4().hex[:3]}_{current_time_ms}"
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {config.AI_BEARER_TOKEN}",
        }
        session = await self._get_session()
        if mode == "DEEP_RESEARCH":
            timeout_floor = {"quick": 90.0, "standard": 120.0, "deep": 180.0}[research_level]
            timeout_value = max(config.AI_TIMEOUT_SECONDS, timeout_floor)
            max_tokens = max(max_tokens, {"quick": 1200, "standard": 2500, "deep": 4000}[research_level])
            stream_order = (True, False)
        elif mode == "IMAGE_GENERATION":
            timeout_value = max(config.AI_TIMEOUT_SECONDS, 90.0)
            stream_order = (True, False)
        else:
            timeout_value = max(config.AI_TIMEOUT_SECONDS, 75.0 if thinking_enabled else 50.0)
            stream_order = (False, True)
        for stream_flag in stream_order:
            raw_payload = self._build_payload(
                prompt=latest_query,
                message_id=message_id,
                current_time_ms=current_time_ms,
                max_tokens=max_tokens,
                temperature=temperature,
                use_web_search=bool(web_search),
                stream=stream_flag,
                model_override=chosen_model,
                thinking_enabled=bool(thinking_enabled),
                thinking_level=thinking_level,
                research_level=research_level,
                messages_override=messages,
                chat_id_override=chat_id,
                session_id_override=session_id,
                session_type=mode,
                image_options=image_options,
                image_inputs=image_inputs,
                image_edit=bool(image_edit),
            )
            async with session.post(
                config.AI_API_URL,
                json=encrypt_payload(raw_payload),
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=timeout_value),
            ) as response:
                raw_body = await response.text()
                if response.status >= 400:
                    return {"ok": False, "error": f"AI upstream HTTP {response.status}:{raw_body[:200]}"}
                answer, thoughts, images = parse_ai_raw_full(raw_body)
                if answer or thoughts or images:
                    return {
                        "ok": True,
                        "model": chosen_model,
                        "session_type": mode,
                        "answer": answer or thoughts or ("Generated image ready." if images else ""),
                        "thoughts": thoughts if answer else "",
                        "images": images,
                        "thinking_enabled": bool(thinking_enabled or mode == "DEEP_RESEARCH"),
                        "thinking_level": thinking_level if (thinking_enabled or mode == "DEEP_RESEARCH") else "off",
                        "research_level": research_level if mode == "DEEP_RESEARCH" else "off",
                        "web_search": bool(web_search or mode == "DEEP_RESEARCH"),
                    }
        return {"ok": False, "error": "AI returned no extractable response."}



