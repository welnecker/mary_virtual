"""Piloto Telegram isolado do estado narrativo principal.

Sem worker contínuo: fragmento Streamlit consulta getUpdates enquanto a sessão está aberta.
Nunca registra token ou mensagens em logs. Não usar em produção multiusuário sem
persistência transacional de offset/estado e um serviço receptor durável.
"""
from __future__ import annotations

from copy import deepcopy
from io import BytesIO
from PIL import Image
from datetime import datetime, timezone
from uuid import uuid4
import logging
import re

import json
from typing import Any
import requests
from persistence import open_or_create_book, _ensure_worksheet
import streamlit as st

from direct_script import (
    load_direct_script_rows, build_direct_writer_prompt, build_direct_correction_messages,
    hurt_loop_max_interactions, resolve_hurt_loop_row,
    ensure_direct_state, register_direct_user_reply, current_direct_row,
    mark_direct_line_emitted, is_blocked_direct_row,
)
from direct_semantic_director import validate_direct_semantic_turn
from generation_guard import validate_and_repair
from token_usage import budget_status, interaction_budget, private_call
from cellular_engine import decide, dialogue_turn, dynamic, validate_script
from scene_images import find_scene_image
from direct_script import inline_sounds_from_guide
from sound_display import telegram_sound_entities
from emotional_contract import assessment_messages, normalize_assessment, conflict_snapshot, literal_evidence
from user_understanding_audit import analyze_user_understanding
from conversation_state import normalize_conversation_state
from openrouter_client import OpenRouterError, chat
from output_filter import direct_output_issue, looks_like_action_narration, parse_mary_components, sanitize_mary_output

_TIMEOUT = 15
_SCRIPT = "Celular1"
_TAB = "MARY_CELULAR"
_RECEIVED_TAB = "MARY_CELULAR_RECEBIDO"
_RECEIVED_SCRIPT = "Recebido1"

_TARGET_RECEIVED = re.compile(r"celular_rec([1-9]\d*)", re.I)
_TARGET_OUTGOING = re.compile(r"celular([1-9]\d*)", re.I)



_AUDIT_TAB = "TELEGRAM_AUDIT"
_AUDIT_HEADERS = [
    "event_id", "created_at_utc", "run_id", "chapter_id",
    "chapter_instance_id", "parent_order", "trigger_id", "marker",
    "subscript", "direction", "interlocutor", "event",
    "status_before", "status_after", "subscript_order", "outcome",
    "loop_attempts", "loop_limit", "telegram_update_id",
    "telegram_message_id", "error_type",
]
_LOG = logging.getLogger(__name__)


def _audit_event(
    state: dict, event: str, *, before: str = "", after: str = "",
    order: int = 0, update_id: int = 0, message_id: int = 0,
    error_type: str = "",
) -> None:
    """Registro técnico best-effort; não grava texto, token, chat_id nem prompts."""
    if state.get("transient"):
        return
    try:
        creds, spreadsheet_id = _credentials()
        book = open_or_create_book(service_account_info=creds, spreadsheet_id=spreadsheet_id)
        worksheet = _ensure_worksheet(book, _AUDIT_TAB, _AUDIT_HEADERS)
        story = st.session_state.get("story_state") or {}
        narrative = story.get("narrative") or {}
        values = {
            "event_id": uuid4().hex,
            "created_at_utc": datetime.now(timezone.utc).isoformat(),
            "run_id": str(st.session_state.get("run_id") or ""),
            "chapter_id": str(narrative.get("chapter_id") or ""),
            "chapter_instance_id": str(narrative.get("chapter_instance_id") or ""),
            "parent_order": str(state.get("parent_order") or ""),
            "trigger_id": str(state.get("trigger_id") or ""),
            "marker": str(state.get("marker") or ""),
            "subscript": str(state.get("script_name") or ""),
            "direction": "received" if state.get("incoming") else "outgoing",
            "interlocutor": str(state.get("interlocutor") or ""),
            "event": event,
            "status_before": before,
            "status_after": after or str(state.get("status") or ""),
            "subscript_order": str(order or ""),
            "outcome": str(state.get("outcome") or ""),
            "loop_attempts": str((state.get("loop") or {}).get("attempts") or ""),
            "loop_limit": str((state.get("loop") or {}).get("max_attempts") or ""),
            "telegram_update_id": str(update_id or ""),
            "telegram_message_id": str(message_id or ""),
            "error_type": error_type,
        }
        worksheet.append_row(
            [values.get(col, "") for col in _AUDIT_HEADERS],
            value_input_option="RAW",
        )
    except Exception as exc:
        # Logs nunca devem impedir a resposta, reiniciar a chamada nem duplicar mensagens.
        _LOG.warning("TELEGRAM_AUDIT_FAILED type=%s", type(exc).__name__)


def resolve_telegram_script(marker: str) -> tuple[str, str, bool]:
    """Traduz exclusivamente a coluna TELEGRAM do roteiro mãe."""
    marker = str(marker or "").strip()
    incoming_match = _TARGET_RECEIVED.fullmatch(marker)
    if incoming_match:
        return _RECEIVED_TAB, f"Recebido{incoming_match.group(1)}", True
    outgoing_match = _TARGET_OUTGOING.fullmatch(marker)
    if outgoing_match:
        return _TAB, f"Celular{outgoing_match.group(1)}", False
    raise ValueError(f"Marcador TELEGRAM desconhecido: {marker!r}")


# Identidade definida pela cena principal; nunca presumir o nome do usuário.
_NAME = r"([A-ZÀ-Ý][A-Za-zÀ-ÿ'’-]{1,39}(?:\s+[A-ZÀ-Ý][A-Za-zÀ-ÿ'’-]{1,39})?)"
# A modalidade/canal da chamada não é o nome do destinatário.
_OUTGOING_CALL = re.compile(
    r"\b(?:chamada|ligação)(?:\s+de\s+voz)?(?:\s+(?:pelo|via|no)\s+Telegram)?"
    r"\s+(?:para|pro|pra|ao|à)\s+(?-i:([A-ZÀ-Ý][a-zà-ÿ'’-]{1,39}))\b", re.I
)
# Em mensagens, o canal pode aparecer antes ou depois do interlocutor.
# Preserve a capitalização dos nomes para não capturar palavras da frase.
_MESSAGE_NAME = r"(?-i:([A-ZÀ-Ý][a-zà-ÿ'’-]{1,39}(?:[ \t]+[A-ZÀ-Ý][a-zà-ÿ'’-]{1,39})?))\b"
_MESSAGE_CHANNEL = r"(?:\s+(?:pelo|via|no)\s+Telegram)?"
_MESSAGE_PATTERNS = [
    re.compile(r"\b(?:localiza|abre|procura)\s+o\s+contato\s+(?:de|do|da)\s+" + _MESSAGE_NAME, re.I),
    re.compile(r"\b(?:mensagem|mensagens|chamada|ligação)" + _MESSAGE_CHANNEL
               + r"\s+(?:do|da|de)\s+(?!(?:voz|texto|vídeo|video|telegram|mary)\b)"
               + _MESSAGE_NAME, re.I),
    re.compile(r"\b(?:enviar|envia|enviou|mandar|manda|mandou)\s+(?:uma?\s+)?(?:mensagem|recado)"
               + _MESSAGE_CHANNEL + r"\s+(?:para|pro|pra|ao|à)\s+" + _MESSAGE_NAME, re.I),
]
_CALL_PATTERNS = [
    re.compile(r"\b(?:ligar|telefonar|chamar|mandar\s+(?:mensagem|um\s+recado))\s+(?:para|pro|pra|ao|à)\s+" + _NAME, re.I),
    re.compile(r"\b(?:conversar|falar|dialogar)\s+(?:com|co|c[oa])\s+" + _NAME, re.I),
    re.compile(r"\b" + _NAME + r"\s+(?:tá|está|anda)\s+(?:me\s+)?(?:ligando|chamando|mandando\s+mensagem)", re.I),
    re.compile(r"\b" + _NAME + r"\s+me\s+(?:liga|ligou|chama|chamou|ligando|chamando)", re.I),
    re.compile(r"\b(?:chamada|ligação|mensagem)\s+(?:do|da|de)\s+(?!(?:voz|texto|vídeo|video|telegram)\b)" + _NAME, re.I),
    re.compile(r"\b(?:é|eh)\s+(?:o|a)?\s*" + _NAME + r"\s+(?:me\s+)?(?:ligando|chamando|mandando)", re.I),
]


def extract_call_interlocutor(row: dict, mary_speech: str = "") -> str:
    """Extrai a identidade declarada quando Mary pega/atende o celular."""
    # Na cena de chamada recebida, a identidade vista por Mary no celular
    # prevalece sobre a desculpa que ela conta ao acompanhante.
    marker = str((row or {}).get("telegram_script") or "").strip()
    thought = str((row or {}).get("thought_guide") or "")
    if _TARGET_RECEIVED.fullmatch(marker):
        seen = re.search(r"\b([A-ZÀ-Ý][a-zà-ÿ'’-]{2,35})\s*\?", thought)
        if seen and seen.group(1).casefold() not in {"mary", "deus", "meu"}:
            return seen.group(1)
    fields = [
        # A autoria da linha mãe é a referência primária. A fala gerada
        # pode empregar apelidos como "Doni" para o nome canônico "Donisete".
        str((row or {}).get("speech_guide") or ""),
        str((row or {}).get("action_guide") or ""),
        str(mary_speech or ""),
        str((row or {}).get("thought_guide") or ""),
        str((row or {}).get("interlocutor_direction") or ""),
    ]
    for field in fields:
        if not _TARGET_RECEIVED.fullmatch(marker):
            outgoing = _OUTGOING_CALL.search(field)
            if outgoing:
                return outgoing.group(1)
        for pattern in [*_MESSAGE_PATTERNS, *_CALL_PATTERNS]:
            found = pattern.search(field)
            if found:
                name = found.group(1).strip(" .,!?:;-")
                if name and name.casefold() not in {
                    "mary", "telegram", "celular", "voz", "voz para", "texto", "vídeo", "video"
                }:
                    return name
    return ""



def telegram_parent_line_emitted(row: dict, state: dict, choice_ready: bool = False) -> bool:
    """Gatilho somente depois que Mary publicou a linha da cena mãe."""
    if not row or choice_ready or not str(row.get("telegram_script") or "").strip():
        return False
    order = int(row.get("order", 0) or 0)
    if not order:
        return False
    # O estado de linha automática é distinto da espera por resposta
    # para uma linha normal ou BLOQUEADA.
    return (
        int(state.get("automatic_emitted_order", 0) or 0) == order
        or int(state.get("awaiting_reply_order", 0) or 0) == order
    )


def _secret(name: str) -> str:
    try:
        return str(st.secrets.get(name, "") or "").strip()
    except Exception:
        return ""


def _telegram(method: str, payload: dict | None = None, *, files: dict | None = None) -> dict:
    token = _secret("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError("Configure TELEGRAM_BOT_TOKEN nos Secrets.")
    try:
        url = f"https://api.telegram.org/bot{token}/{method}"
        if files:
            response = requests.post(
                url, data=payload or {}, files=files, timeout=_TIMEOUT,
            )
        else:
            response = requests.post(
                url, json=payload or {}, timeout=_TIMEOUT,
            )
    except requests.RequestException as exc:
        # Exceções de requests podem incluir a URL com o TOKEN do bot.
        raise RuntimeError(
            f"Falha de rede do Telegram em {method} ({type(exc).__name__})."
        ) from None
    # Não expor URL com token no texto de erros.
    if not response.ok:
        raise RuntimeError(f"Telegram não aceitou {method} (HTTP {response.status_code}).")
    result = response.json()
    if not result.get("ok"):
        raise RuntimeError(f"Telegram retornou falha ao executar {method}.")
    return result


def _credentials() -> tuple[dict, str]:
    raw = (st.secrets.get("GOOGLE_CREDS_JSON")
           or st.secrets.get("gcp_service_account")
           or st.secrets.get("GOOGLE_SERVICE_ACCOUNT"))
    if isinstance(raw, str):
        raw = json.loads(raw)
    creds = dict(raw or {})
    if isinstance(creds.get("private_key"), str):
        creds["private_key"] = creds["private_key"].replace("\\n", "\n")
    sheet_id = _secret("MARY_SHEETS_ID")
    if not creds or not sheet_id:
        raise RuntimeError("Credenciais de Google Sheets ausentes.")
    return creds, sheet_id


def _rows(script_name: str = _SCRIPT, worksheet_name: str = _TAB) -> list[dict]:
    creds, sheet_id = _credentials()
    rows = load_direct_script_rows(
        service_account_info=creds,
        spreadsheet_id=sheet_id,
        worksheet_name=worksheet_name,
        script_name=script_name,
    )
    if not rows:
        raise RuntimeError(
            f"Nenhuma linha executável de ROTEIRO={script_name} na aba {worksheet_name}."
        )
    return rows


def _state() -> dict:
    if "_mary_telegram_pilot" not in st.session_state:
        st.session_state["_mary_telegram_pilot"] = {
            "index": 0, "history": [], "offset": 0, "last_message_id": 0,
            "status": "idle", "script_name": "", "trigger_id": "",
            "outcome": "", "worksheet_name": _TAB, "incoming": False,
            "loop": {"active": False, "attempts": 0}, "initialized": False,
            "interlocutor": "",
        }
    return st.session_state["_mary_telegram_pilot"]


def _allowed_chat() -> int:
    value = _secret("TELEGRAM_CHAT_ID")
    if not value or not value.lstrip("-").isdigit():
        raise RuntimeError("Configure TELEGRAM_CHAT_ID nos Secrets após identificar o chat.")
    return int(value)


def _classify_final_reply(
    user_text: str, history: list[dict], model: str,
    interlocutor: str = "interlocutor", final_guide: str = "",
) -> str:
    """Classifica o ACEITE/RECUO apenas se a linha autoral pedir essa decisão."""
    if not user_text.strip():
        raise RuntimeError("Mensagem final ausente; não é possível concluir a chamada.")
    context = "\n".join(
        ("MARY: " if item.get("role") == "assistant" else "INTERLOCUTOR: ")
        + str(item.get("content", ""))
        for item in history
        if isinstance(item, dict) and str(item.get("content", "")).strip()
    )
    result = chat(
        api_key=_secret("OPENROUTER_API_KEY"), model=model,
        messages=[
            {"role": "system", "content": (
                "Classifique o desfecho da MISSÃO ESPECÍFICA DA LINHA AUTORAL, "
                "com base no diálogo cronológico. Responda apenas ACEITE ou RECUO. "
                "ACEITE requer confirmação inequívoca da proposta ou condição "
                "descrita na FALA-GUIA, pelo interlocutor designado. "
                "Considere confirmações anteriores que não tenham sido revogadas. "
                "Uma despedida posterior NÃO cancela uma decisão já confirmada. "
                "RECUO se não houve concordância inequívoca, ou se o interlocutor "
                "REVOGOU explicitamente a confirmação. "
                "Uma recusa anterior superada por confirmação posterior não é recuo. "
                "Não confunda concordar com outro assunto com cumprir a condição. "
                "Nunca invente aceite e nunca substitua a missão da planilha."
            )},
            {"role": "user", "content": (
                "INTERLOCUTOR DEFINIDO PELA CENA: " + interlocutor +
                "\nFALA-GUIA CONDICIONAL DA ÚLTIMA LINHA:\n" + final_guide +
                "\nDIÁLOGO EM ORDEM CRONOLÓGICA:\n" + context +
                "\nÚLTIMA MENSAGEM:\n" + user_text +
                "\nQual o desfecho da missão autoral?"
            )},
        ],
        temperature=0, call_type="TELEGRAM_OUTCOME",
    )
    normalized = str(result or "").strip().upper()
    if normalized not in {"ACEITE", "RECUO"}:
        raise RuntimeError("Classificação inconclusiva; a chamada não avançou.")
    return normalized


class _ProcessingFailure(RuntimeError):
    """Categoria segura, sem prompt, conteúdo da mensagem ou credencial."""
    def __init__(self, category: str, message: str):
        super().__init__(message)
        self.category = category


def _failure_category(exc: Exception) -> str:
    return exc.category if isinstance(exc, _ProcessingFailure) else "message_processing"


def _suggestion_markup(row: dict | None) -> dict:
    """Dica de interface, nunca texto de entrada nem memória do Redator."""
    hint = " ".join(str((row or {}).get("user_suggestion") or "").split())
    if not hint:
        # Remove o teclado anterior nas linhas sem dica e no encerramento.
        return {"remove_keyboard": True}
    # Limite da Bot API; corte também seguro para caracteres fora do BMP.
    hint = hint.encode("utf-16-le")[:128].decode("utf-16-le", errors="ignore")
    # A Bot API exige um botão. O comando /digitar não entra no roteiro:
    # o receptor já ignora mensagens iniciadas por "/".
    return {
        "keyboard": [[{"text": "/digitar"}]],
        "resize_keyboard": True,
        "one_time_keyboard": True,
        "is_persistent": False,
        "input_field_placeholder": hint,
    }


def _send_confirmed_message(chat_id: int, speech: str, suggestion_row: dict | None = None, *, sound_row: dict | None = None) -> dict:
    try:
        payload = {"chat_id": chat_id, "text": speech}
        entities = telegram_sound_entities(speech, inline_sounds_from_guide((sound_row or {}).get("speech_guide", "")))
        if entities:
            payload["entities"] = entities
        markup = _suggestion_markup(suggestion_row)
        if markup:
            payload["reply_markup"] = markup
        result = _telegram("sendMessage", payload)
        if not int(result.get("result", {}).get("message_id", 0) or 0):
            raise RuntimeError("missing message id")
        return result
    except Exception:
        # O servidor pode ter recebido a mensagem; jamais repetir automaticamente.
        raise _ProcessingFailure(
            "telegram_delivery_uncertain", "Entrega Telegram inconclusiva; confira o chat."
        ) from None


def _send_scene_image(state: dict, row: dict, chat_id: int, *, hurt: bool = False) -> None:
    """Ilustração opcional, somente após confirmação da fala; nunca reenvia em erro."""
    order = int(row.get("order") or 0)
    script = str(row.get("script_name") or state.get("script_name") or "")
    try:
        path = find_scene_image(script, order, hurt=hurt)
        if path is None:
            return
        # Deduplicar por arquivo dentro da chamada, inclusive fallback de orgulho.
        key = path.name
        attempted = state.setdefault("scene_image_attempts", [])
        if key in attempted:
            return
        # Marcar antes de enviar: timeout pode significar entrega já realizada.
        attempted.append(key)
        with Image.open(path) as source:
            frame = source.convert("RGB")
            frame.thumbnail((2048, 2048))
            # sendPhoto usa JPEG/PNG; o arquivo WebP original permanece intacto.
            buffer = BytesIO()
            frame.save(buffer, format="JPEG", quality=90, optimize=True)
        result = _telegram(
            "sendPhoto", {"chat_id": chat_id},
            files={"photo": ("scene.jpg", buffer.getvalue(), "image/jpeg")},
        )
        photo_id = int(result.get("result", {}).get("message_id", 0) or 0)
        if not photo_id:
            raise RuntimeError("missing photo message id")
        _audit_event(state, "scene_image_sent", order=order, message_id=photo_id)
    except Exception as exc:
        # Falha de mídia não desfaz fala confirmada, não trava cursor e não
        # dispara nova geração; não registrar URL, token ou conteúdo privado.
        _LOG.warning("TELEGRAM_SCENE_IMAGE_FAILED type=%s", type(exc).__name__)
        _audit_event(state, "scene_image_error", order=order, error_type=type(exc).__name__)


def _literal_opening(row, rows, history, user_text, incoming):
    """Only an explicitly authored first outgoing message may bypass generation."""
    guide = str(row.get("speech_guide") or "").strip()
    match = re.fullmatch(r"Literal\s+Mary\s*:\s*(.*)", guide, re.I | re.S)
    if not match:
        return None
    if (incoming or history or user_text or not rows or not is_blocked_direct_row(row)
            or row.get("order") != rows[0].get("order")):
        raise _ProcessingFailure("invalid_speech", "Literal Mary exige abertura bloqueada de saída.")
    text = match.group(1).strip()
    if (not text or len(text.encode("utf-16-le")) > 8192
            or re.search(r"(?im)^\s*(?:interpretar|literal)\s+[^:\n]+:|\[(?:fala|ação|pensamento)\]", text)
            or direct_output_issue("[FALA] " + text) or looks_like_action_narration(text)):
        raise _ProcessingFailure("invalid_speech", "Confira o texto literal da abertura do celular.")
    return text


@private_call()
@interaction_budget()
def _generate(
    row: dict, rows: list[dict], history: list[dict],
    user_text: str, model: str, outcome: str = "",
    incoming: bool = False, interlocutor: str = "",
    memory: dict | None = None,
) -> str:
    opening = _literal_opening(row, rows, history, user_text, incoming)
    if opening is not None:
        # _send_line still confirms delivery before committing history and cursor.
        return opening
    active_row = dict(row)
    interlocutor = str(interlocutor or "interlocutor").strip()
    # Na primeira linha recebida, o usuário JÁ falou pelo Telegram.
    # PROSSEGUIR=bloqueado significa iniciativa de Mary só na chamada
    # originada pelo Streamlit. Não suprima a mensagem real do destinatário.
    if incoming and user_text.strip() and not history:
        active_row["interaction_mode"] = ""
    goal = row.get("interlocutor_direction", "") if dynamic(row) else ""
    if outcome:
        # Respeita os dois ramos autorais da própria planilha; não inventa uma
        # missão nova para o roteiro quando a decisão já está escrita na linha.
        guide = str(row.get("speech_guide", "") or "")
        label = "ACEITE:" if outcome == "ACEITE" else "RECUO:"
        other = "RECUO:" if outcome == "ACEITE" else "ACEITE:"
        pattern = re.compile(re.escape(label) + r"\s*(.*?)(?=" + re.escape(other) + r"|\Z)", re.I | re.S)
        match = pattern.search(guide)
        if not match:
            raise RuntimeError("A linha final não descreve o ramo autoral selecionado.")
        fragment = match.group(1).strip()
        fragment = re.sub(r"\n+\s*Não antecipar.*$", "", fragment, flags=re.I | re.S)
        active_row["speech_guide"] = (
            "Interpretar: Mary responde à mensagem real de " + interlocutor + ". "
            + fragment + " Não antecipar acontecimentos posteriores."
        )
    previous_mary = next(
        (str(item.get("content") or "") for item in reversed(history)
         if item.get("role") == "assistant"), ""
    )
    memory = memory if isinstance(memory, dict) else {}
    previous_state = normalize_conversation_state(memory.get("direct_conversation_state"))
    facts = list(memory.get("direct_recent_user_facts") or [])[-16:]
    understanding = {"recent_user_facts": facts}
    if user_text.strip():
        understanding = analyze_user_understanding(
            api_key=_secret("OPENROUTER_API_KEY"),
            model=_secret("MARY_DIRECTOR_MODEL") or model,
            fallback_model=_secret("MARY_FALLBACK_MODEL") or None,
            user_text=user_text, user_scene_direction="",
            previous_mary_text=previous_mary,
            recent_messages=history,
            recent_user_facts=facts,
            previous_conversation_state=previous_state,
            active_interlocutor=interlocutor,
            instant_memory=str(active_row.get("instant_memory") or ""),
            permanent_memory=str(active_row.get("permanent_memory") or ""),
            physical_memory=str(active_row.get("physical_memory") or ""),
            initial_description=str(active_row.get("initial_description") or ""),
            revelation_policy=str(active_row.get("revelation_policy") or ""),
            **({"cellular_goal": goal} if goal else {}),
        )
    if goal and user_text.strip():
        turn = decide(understanding["cellular_intent"], memory.get("replies", 0),
                      memory.get("delays", 0))
        active_row = dialogue_turn(active_row, turn)
        memory.update(replies=turn.replies, delays=turn.delays, decision=turn)
    prompt = build_direct_writer_prompt(
        row=active_row, all_rows=rows, recent_messages=history,
        user_text=user_text, active_interlocutor=interlocutor,
        character_name=interlocutor, interpretation=understanding,
        previous_mary_text=previous_mary,
        previous_conversation_state=previous_state,
    )
    prompt += (
        "\n\nCANAL TELEGRAM: somente a fala verbal de Mary será enviada. "
        "Escreva [FALA] como mensagem natural, concisa, sem narração de gestos, "
        "digitação, celular ou aplicativo. Não antecipe linhas futuras; "
        "não invente resposta do destinatário."
    )
    messages = [{"role": "system", "content": prompt}]
    if user_text:
        messages.append({"role": "user", "content": user_text})
    def write(request_messages):
        try:
            return chat(
                api_key=_secret("OPENROUTER_API_KEY"), model=model,
                messages=request_messages, temperature=0.6, call_type="TELEGRAM_PILOT",
            )
        except OpenRouterError as exc:
            raise _ProcessingFailure("model_error", f"Falha do Redator: {exc}") from exc

    def check(parts, speech, **options):
        return validate_direct_semantic_turn(
            api_key=_secret("OPENROUTER_API_KEY"),
            model=_secret("MARY_DIRECTOR_MODEL") or model,
            fallback_model=_secret("MARY_FALLBACK_MODEL") or None,
            row=active_row, interpretation=understanding, mary_text=speech,
            mary_thought=parts["thought"], mary_action=parts["action"],
            user_text=user_text, line_dialogue=history, **options,
        )

    def audit(status, attempt, candidate, evaluation, targets):
        _audit_event(
            _state(), "staged_validation", order=int(row.get("order") or 0),
            error_type=status,

        )
        _LOG.info(
            "TELEGRAM_STAGED_VALIDATION order=%s status=%s attempt=%s targets=%s budget=%s",
            row.get("order"), status, attempt + 1, sorted(targets), budget_status(),
        )

    try:
        raw, _ = validate_and_repair(
            write(messages), validate=check, audit=audit, speech_required=True,
            correct=lambda candidate, instructions: write(build_direct_correction_messages(
                row=active_row, candidate=candidate, instructions=instructions,
                recent_messages=history, user_text=user_text,
                interpretation=understanding, previous_mary_text=previous_mary,
                previous_conversation_state=previous_state,
                active_interlocutor=interlocutor, character_name=interlocutor,
                telegram=True,
            )),
        )
    except OpenRouterError as exc:
        raise _ProcessingFailure("semantic_rejected", str(exc)) from exc
    speech = sanitize_mary_output(parse_mary_components(raw)["speech"])
    # Memória provisória: somente o chamador confirma após sendMessage.
    # Não promover paráfrases ou inferências do classificador a fatos.
    supplied = understanding.get("recent_user_facts", facts)
    grounded = list(facts)
    if isinstance(supplied, list):
        for fact in supplied:
            if isinstance(fact, str) and fact.strip() in facts and fact.strip() not in grounded:
                grounded.append(fact.strip())
    # state_changes só entra se for uma declaração literal do interlocutor.
    # Perguntas e hipóteses ficam no histórico, não no cânone.
    changes = understanding.get("state_changes", [])
    if isinstance(changes, list) and "?" not in user_text:
        for fact in changes:
            if (isinstance(fact, str) and len(fact.strip()) >= 5
                    and fact.strip().casefold() in user_text.casefold()
                    and fact.strip() not in grounded):
                grounded.append(fact.strip())
    memory["direct_recent_user_facts"] = grounded[-16:]
    # Estado literal, sem uma nova chamada de análise de Mary.
    memory["direct_conversation_state"] = normalize_conversation_state({
        "speaker": "MARY", "target": interlocutor, "meaning": speech,
    })
    return speech


def _emotional_assessment(
    row: dict, loop_state: dict, user_text: str, history: list[dict],
    model: str, interlocutor: str = "interlocutor",
) -> dict:
    """Contrato compartilhado, com histórico cronológico da chamada."""
    author_loop = dict(row.get("_emotional_loop_row") or {})
    if not user_text.strip() or not author_loop:
        return {}
    raw = chat(
        api_key=_secret("OPENROUTER_API_KEY"),
        model=_secret("MARY_DIRECTOR_MODEL") or model,
        fallback_model=_secret("MARY_FALLBACK_MODEL") or None,
        messages=assessment_messages(row, author_loop, loop_state, history,
                                     user_text, interlocutor),
        temperature=0, max_tokens=650, call_type="TELEGRAM_EMOTION",
    )
    return normalize_assessment(raw, user_text)


def _prepare_emotional_row(
    row: dict, state: dict, user_text: str, model: str
) -> tuple[dict, dict, bool]:
    """Decide sobre LOOP antes de enviar; a atualização só vale após sendMessage."""
    loop = deepcopy(state.get("loop") or {"active": False, "attempts": 0})
    guide = dict(row.get("_emotional_loop_row") or {})
    if not guide:
        return row, loop, False
    assessment = _emotional_assessment(
        row, loop, user_text, list(state.get("history", [])), model,
        str(state.get("interlocutor") or "interlocutor"),
    )
    repairing = (
        bool(loop.get("active"))
        and assessment.get("forgiven") is True
        and literal_evidence(assessment.get("repair_evidence"), user_text)
        and not any(assessment.get(k) is True for k in ("violation", "frustration", "rejected"))
    )
    if repairing:
        loop = {"active": False, "attempts": 0}
        state["last_emotional_assessment"] = {"repaired": True}
        return row, loop, False
    if assessment:
        # Registro mínimo para diagnóstico, sem guardar mensagem privada ou
        # expor o texto do usuário no painel.
        state["last_emotional_assessment"] = {
            key: bool(assessment.get(key))
            for key in ("violation", "frustration", "rejected", "forgiven")
        }
    just_activated = False
    if not loop.get("active") and any(
        assessment.get(key) is True for key in ("violation", "frustration", "rejected")
    ):
        just_activated = True
        loop = {
            "active": True, "attempts": 0,
            "max_attempts": hurt_loop_max_interactions(guide),
            "negative_rule": str(row.get("negative_prompt") or ""),
            "hurt_style": str(row.get("hurt_style") or ""),
            "origin_order": int(row.get("order") or 0),
            **conflict_snapshot(row, assessment),
        }
    if not loop.get("active"):
        return row, loop, False
    max_attempts = max(1, int(loop.get("max_attempts", 3) or 3))
    if not just_activated:
        loop["attempts"] = min(max_attempts, int(loop.get("attempts", 0)) + 1)
    origin = dict(loop.get("origin_context") or row)
    origin["conflict_reason"] = loop.get("conflict_reason", "")
    resolved = resolve_hurt_loop_row(guide, origin, int(loop["attempts"]), max_attempts)
    return resolved, loop, loop["attempts"] >= max_attempts


def _call_memory(state: dict) -> dict:
    """Cópia de trabalho isolada por chamada, inclusive sessões antigas."""
    return {
        "direct_recent_user_facts": deepcopy(state.get("direct_recent_user_facts") or []),
        "direct_conversation_state": normalize_conversation_state(state.get("direct_conversation_state")),
    }


def _send_emotional_reply(
    row: dict, rows: list[dict], state: dict, chat_id: int,
    model: str, user_text: str,
) -> bool:
    emotional_row, new_loop, exhausted = _prepare_emotional_row(
        row, state, user_text, model
    )
    if not new_loop.get("active"):
        state["loop"] = new_loop
        return False
    memory = _call_memory(state)
    speech = _generate(
        emotional_row, rows, list(state["history"]), user_text, model,
        incoming=bool(state.get("incoming")),
        interlocutor=str(state.get("interlocutor") or ""), memory=memory,
    )
    reply = _send_confirmed_message(chat_id, speech, emotional_row if not exhausted else None, sound_row=emotional_row)
    state["last_message_id"] = int(reply.get("result", {}).get("message_id", 0) or 0)
    state["history"].append({"role": "user", "content": user_text})
    state["history"].append({"role": "assistant", "content": speech})
    state["loop"] = new_loop
    state.update(memory)
    _audit_event(
        state, "loop_reply" if not exhausted else "loop_exhausted",
        before="active", after="rejected" if exhausted else "active",
        order=int(row.get("order") or 0),
        message_id=state["last_message_id"],
    )
    if exhausted:
        # Exaustão do LOOP impede retorno automático, mas permite reiniciar
        # a mesma chamada pela interface, sem saltar a linha mãe.
        state["status"] = "rejected"
        state["outcome"] = "LOOP_EXHAUSTED"
        state["rejection_details"] = {
            "source": "emotional_loop",
            "script_name": str(state.get("script_name") or ""),
            "origin_order": int(new_loop.get("origin_order", 0) or 0),
            "attempts": int(new_loop.get("attempts", 0) or 0),
            "max_attempts": int(new_loop.get("max_attempts", 0) or 0),
        }
    # A imagem emocional usa a linha que originou a reação, não a ordem 0.
    image_row = dict(row)
    image_row["order"] = int(new_loop.get("origin_order") or row.get("order") or 0)
    _send_scene_image(state, image_row, chat_id, hurt=True)
    return True


@private_call()
@interaction_budget()
def _send_line(
    rows: list[dict], state: dict, chat_id: int, model: str,
    user_text: str = "",
) -> None:
    # Reusa exatamente o estado de progressão do roteiro direto. O avanço
    # ocorre em cópia; a versão vigente só muda após sendMessage confirmado.
    narrative = {
        "direct_script": deepcopy(state.get("direct_script"))
    }
    direct_state = ensure_direct_state(narrative, rows)
    if user_text and state.get("history") and not dynamic(current_direct_row(rows, direct_state) or {}):
        register_direct_user_reply(direct_state, rows, user_text)
    row = current_direct_row(rows, direct_state)
    if not row:
        raise RuntimeError("O roteiro do celular já terminou.")
    index = int(direct_state["index"])
    is_final = index == len(rows) - 1
    outcome = (
        _classify_final_reply(
            user_text, list(state["history"]), model,
            str(state.get("interlocutor") or "interlocutor"),
            str(row.get("speech_guide") or ""),
        )
        if is_final and not dynamic(row) and "ACEITE:" in str(row.get("speech_guide", "")).upper()
        else ""
    )
    memory = _call_memory(state)
    if dynamic(row):
        memory.update(replies=state.get("replies", 0), delays=state.get("delays", 0))
    speech = _generate(
        row, rows, list(state["history"]), user_text, model, outcome,
        incoming=bool(state.get("incoming")),
        interlocutor=str(state.get("interlocutor") or ""), memory=memory,
    )
    # A próxima entrada será interpretada na próxima linha do sub-roteiro.
    turn = memory.pop("decision", None)
    if dynamic(row) and user_text and turn is None:
        raise RuntimeError("Decisão dinâmica ausente.")
    continuing = dynamic(row) and (not turn or turn.status == "active")
    suggestion_row = rows[index + 1] if not is_final else None
    result = _send_confirmed_message(chat_id, speech, suggestion_row, sound_row=row)
    if not continuing:
        mark_direct_line_emitted(direct_state, row, rows)
    state["direct_script"] = deepcopy(direct_state)
    state.update(memory)
    msg = result.get("result", {})
    state["last_message_id"] = int(msg.get("message_id", 0) or 0)
    if user_text:
        state["history"].append({"role": "user", "content": user_text})
    state["history"].append({"role": "assistant", "content": speech})
    # O índice da próxima mensagem é derivado do cursor autoral, e não
    # de uma contagem independente do Telegram.
    state["index"] = int(direct_state["index"])
    if turn:
        state.update(status=turn.status, outcome=turn.result)
    elif is_final and not continuing:
        state["final_speech_guide"] = str(row.get("speech_guide") or "")
        state["outcome"] = outcome
        if state.get("incoming"):
            # Chamada recebida conclui sua missão; o roteiro mãe dá a
            # continuidade já escrita, independentemente do ramo da despedida.
            state["status"] = "approved"
        else:
            # Para CelularN, somente um desfecho condicional autoral pode
            # bloquear; roteiros sem ACEITE/RECUO terminam normalmente.
            state["status"] = ("approved" if not outcome or outcome == "ACEITE"
                               else "rejected")
    _audit_event(
        state, "subscript_completed" if is_final and not continuing else "line_sent",
        before="active",
        order=int(row.get("order") or 0),
        message_id=state["last_message_id"],
    )
    # A foto é complementar à fala já confirmada e ao estado já avançado.
    # Não substituir last_message_id pelo ID da foto: uma resposta do usuário
    # enviada entre fala e foto continua elegível para o próximo turno.
    if not dynamic(row) or not user_text:
        _send_scene_image(state, row, chat_id)
    if turn and turn.status != "active":
        _discard_dialogue(state, turn.status)


def _discard_dialogue(state, status):
    trigger = state.get("trigger_id")
    state.clear()
    state.update(trigger_id=trigger, status=status, transient=True)


def telegram_call_status(trigger_id: str) -> str:
    """Consulta o estado sem criar uma chamada nem enviar mensagens."""
    state = _state()
    if state.get("trigger_id") != trigger_id:
        return "idle"
    return str(state.get("status", "idle"))


def release_telegram_call(trigger_id: str) -> None:
    """Libera o bot para mensagens espontâneas após o retorno à cena principal."""
    state = _state()
    if state.get("trigger_id") == trigger_id and state.get("status") in {"approved", "declined"}:
        state["status"] = "finished"
        _audit_event(state, "parent_resumed", before="approved", after="finished")
        _discard_dialogue(state, "finished")


def recheck_rejected_encounter(model: str) -> str:
    """Reavalia uma conclusão antiga sem reenviar fala nem avançar linha."""
    state = _state()
    if (
        state.get("status") != "rejected"
        or state.get("incoming")
        or state.get("outcome") != "RECUO"
        or len(state.get("history") or []) < 2
        or not bool((state.get("direct_script") or {}).get("completed"))
    ):
        raise RuntimeError("Não há conclusão de encontro válida para reavaliar.")
    history = list(state["history"])
    last_user_index = next(
        (idx for idx in range(len(history) - 1, -1, -1)
         if history[idx].get("role") == "user"), None
    )
    if last_user_index is None:
        raise RuntimeError("Resposta final do interlocutor indisponível.")
    outcome = _classify_final_reply(
        str(history[last_user_index].get("content") or ""),
        history[:last_user_index], model,
        str(state.get("interlocutor") or "interlocutor"),
        str(state.get("final_speech_guide") or ""),
    )
    if outcome == "ACEITE":
        state["outcome"] = "ACEITE"
        state["status"] = "approved"
    return outcome


def _latest_offset() -> int:
    # Offset negativo consulta somente a atualização mais recente, evitando
    # reabrir conversas a partir de centenas de updates antigos no servidor.
    updates = _telegram("getUpdates", {
        "offset": -1, "timeout": 0, "limit": 1,
    }).get("result", [])
    return max((int(event["update_id"]) for event in updates), default=-1) + 1


def ensure_telegram_call(
    trigger_id: str, marker: str, model: str, interlocutor: str = "",
) -> str:
    """O roteiro mãe autoriza uma única chamada numerada, enviada ou recebida."""
    if not trigger_id or not marker:
        raise ValueError("Identificador e marcador TELEGRAM são obrigatórios.")
    worksheet, script_name, incoming = resolve_telegram_script(marker)
    state = _state()
    if state.get("trigger_id") == trigger_id and state.get("status") != "idle":
        return str(state["status"])
    if state.get("status") in {"active", "waiting", "rejected", "starting", "start_error", "reply_error"}:
        raise RuntimeError("Existe outra chamada pendente; conclua a anterior primeiro.")
    interlocutor = str(interlocutor or "").strip()
    if not interlocutor:
        raise RuntimeError(
            "O roteiro mãe deve identificar quem Mary chama ou atende. "
            "Escreva o nome do personagem na DESCRIÇÃO-GUIA ou FALA-GUIA da linha."
        )
    # Verificar a existência do roteiro antes de travar a linha principal.
    rows = _rows(script_name, worksheet)
    validate_script(rows)
    chat_id = _allowed_chat()
    offset = _latest_offset()  # Mensagens anteriores ao gatilho não contam.
    state.clear()
    state.update({
        "index": 0, "history": [], "offset": offset, "last_message_id": 0,
        "status": "waiting" if incoming else "starting",
        "transient": dynamic(rows[-1]),
        "script_name": script_name, "worksheet_name": worksheet,
        "trigger_id": trigger_id, "incoming": incoming,
        "interlocutor": interlocutor, "marker": marker,
        "parent_order": str(trigger_id).rsplit(":", 1)[-1],
        "loop": {"active": False, "attempts": 0},
        "outcome": "", "initialized": True,
        "last_emotional_assessment": {}, "rejection_details": {},
        "direct_recent_user_facts": [], "direct_conversation_state": {},
    })
    if incoming:
        # Uma chamada recebida aguarda a primeira entrada real do usuário.
        # O teclado personalizado exige mensagem do bot; o aviso não é fala de Mary.
        if rows and _suggestion_markup(rows[0]).get("input_field_placeholder"):
            try:
                notice = _send_confirmed_message(chat_id, "Orientador de interação — inicie a conversa.", rows[0])
                state["last_message_id"] = int(notice["result"]["message_id"])
            except Exception as exc:
                # A dica é opcional: não bloquear a chamada nem repetir envio incerto.
                _audit_event(state, "suggestion_notice_error", error_type=_failure_category(exc))
        _audit_event(state, "call_waiting", before="idle", after="waiting")
        return "waiting"
    try:
        _send_line(rows, state, chat_id, model)
    except Exception as exc:
        state["status"] = "start_error"
        state["error_type"] = _failure_category(exc)
        _audit_event(state, "processing_error", before="starting", order=1,
                     error_type=state["error_type"])
        raise
    if state["status"] == "starting":
        state["status"] = "active"
    _audit_event(state, "call_initiated", before="idle", after=state["status"])
    return state["status"]


def _restart_call(model: str) -> None:
    state = _state()
    trigger_id = str(state.get("trigger_id") or "")
    marker = str(state.get("marker") or "")
    if not trigger_id or not marker:
        raise RuntimeError("Nenhuma chamada vinculada ao roteiro mãe para reiniciar.")
    interlocutor = str(state.get("interlocutor") or "")
    # Não criar um segundo sub-roteiro; repetir só o gatilho autoral atual.
    state["status"] = "idle"
    _audit_event(state, "call_restart_requested", before="rejected", after="idle")
    ensure_telegram_call(trigger_id, marker, model, interlocutor)


def _start_received(event: dict, model: str) -> None:
    """Atende somente o RecebidoN previamente autorizado por MINHA_SUGESTAO."""
    state = _state()
    if state.get("status") != "waiting" or not state.get("incoming"):
        return
    user_text = str(event.get("message", {}).get("text") or "").strip()
    if not user_text or user_text.startswith("/"):
        return
    rows = _rows(
        str(state["script_name"]), str(state["worksheet_name"])
    )
    chat_id = _allowed_chat()
    temporary = deepcopy(state)
    temporary["status"] = "starting"
    # O texto que ativou a chamada é a entrada REAL da linha 1.
    if dynamic(rows[-1]) or not _send_emotional_reply(
        rows[0], rows, temporary, chat_id, model, user_text
    ):
        _send_line(rows, temporary, chat_id, model, user_text)
    if "history" in temporary:
        temporary["offset"] = int(event["update_id"]) + 1
    if temporary["status"] == "starting":
        temporary["status"] = "active"
    state.clear()
    state.update(temporary)
    _audit_event(
        state, "incoming_activated", before="waiting",
        order=1, update_id=int(event["update_id"]),
    )


@private_call()
@interaction_budget()
def _check_reply(model: str) -> str:
    state = _state()
    status = str(state.get("status", "idle"))
    if status not in {"waiting", "active"}:
        return "Nenhuma chamada do roteiro mãe aguardando mensagens."
    chat_id = _allowed_chat()
    data = _telegram("getUpdates", {
        "offset": int(state.get("offset", 0)), "timeout": 0, "limit": 50,
    }).get("result", [])
    pending = [
        event for event in data
        if event.get("message", {}).get("chat", {}).get("id") == chat_id
        and event.get("message", {}).get("text")
        and not str(event["message"]["text"]).startswith("/")
        and int(event["message"].get("message_id", 0))
            > int(state.get("last_message_id", 0))
    ]
    if not pending:
        if data:
            state["offset"] = max(int(x["update_id"]) for x in data) + 1
        return "Nenhuma mensagem nova do chat autorizado."
    event = pending[0]
    try:
        if status == "waiting":
            _start_received(event, model)
            return "Chamada recebida; Mary iniciou o sub-roteiro autorizado."
        rows = _rows(str(state["script_name"]), str(state["worksheet_name"]))
        row = rows[int(state["index"])]
        validate_script(rows)
        if state.get("transient") and not dynamic(rows[-1]):
            raise RuntimeError("O roteiro dinâmico mudou durante a chamada.")
        user_text = str(event["message"]["text"])
        if dynamic(rows[-1]) or not _send_emotional_reply(row, rows, state, chat_id, model, user_text):
            _send_line(rows, state, chat_id, model, user_text)
        if "history" in state:
            state["offset"] = int(event["update_id"]) + 1
        _audit_event(
            state, "incoming_processed", before=status,
            update_id=int(event["update_id"]),
        )
        return "Mensagem recebida e interpretada pela Mary."
    except Exception as exc:
        # Pausa a repetição automática em caso de falha de LLM ou de rede.
        # sendMessage pode ter sido entregue mesmo sem confirmação.
        state["status"] = "start_error" if status == "waiting" else "reply_error"
        state["failed_update_id"] = int(event["update_id"])
        state["error_type"] = _failure_category(exc)
        state["resume_status"] = status
        _audit_event(
            state, "processing_error", before=status,
            update_id=int(event["update_id"]),
            order=int(row.get("order") or 0) if status == "active" and "row" in locals() else 1,
            error_type=state["error_type"],
        )
        raise


def render_telegram_sidebar(model: str) -> None:
    st.divider()
    st.subheader("Telegram — Mary")
    if not _secret("TELEGRAM_BOT_TOKEN"):
        st.caption("Configure TELEGRAM_BOT_TOKEN nos Secrets para habilitar o piloto.")
        return
    if not _secret("TELEGRAM_CHAT_ID"):
        st.caption("Abra o bot, envie /start e clique em Identificar chat.")
        if st.button("Identificar chat Telegram", key="telegram_discover", use_container_width=True):
            try:
                updates = _telegram("getUpdates", {"timeout": 0, "limit": 25}).get("result", [])
                ids = sorted({
                    int(item.get("message", {}).get("chat", {}).get("id"))
                    for item in updates
                    if item.get("message", {}).get("chat", {}).get("type") == "private"
                })
                if ids:
                    st.info("IDs detectados: " + ", ".join(str(i) for i in ids)
                            + ". Configure o seu em TELEGRAM_CHAT_ID.")
                else:
                    st.warning("Nenhum chat identificado. Envie uma mensagem e tente novamente.")
            except Exception as exc:
                st.error(str(exc))
        return

    state = _state()
    status = str(state.get("status", "idle"))
    script_name = str(state.get("script_name") or "(nenhum)")
    interlocutor = str(state.get("interlocutor") or "(não definido)")
    if status == "idle":
        st.caption("Sem chamada pendente. A coluna TELEGRAM do roteiro mãe controla a ativação.")
    elif status not in {"finished", "approved", "declined"}:
        st.caption(
            f"Sub-roteiro {script_name} · personagem {interlocutor} · "
            f"próxima linha {int(state.get('index', 0)) + 1}"
        )
    if status == "waiting":
        st.info("Aguardando mensagem do personagem no Telegram para atender a chamada.")
    elif status == "active":
        st.info("Conversa em andamento. O roteiro mãe permanece suspenso.")
    elif status == "approved":
        st.success("Sub-roteiro concluído; preparando retorno à cena principal.")
    elif status == "declined":
        st.info("Conversa encerrada por recusa definitiva.")
    elif status == "finished":
        st.caption("Chamada encerrada; aguarde o próximo gatilho do roteiro mãe.")
    elif status == "rejected":
        details = dict(state.get("rejection_details") or {})
        outcome = str(state.get("outcome") or "")
        if outcome == "LOOP_EXHAUSTED":
            st.warning(
                "LOOP emocional esgotado. "
                f"Origem: linha {details.get('origin_order', '?')} de {script_name}; "
                f"tentativas: {details.get('attempts', '?')}/"
                f"{details.get('max_attempts', '?')}. "
                "A cena principal continua suspensa."
            )
            if state.get("last_emotional_assessment"):
                st.caption(
                    "Última classificação emocional: "
                    + str(state["last_emotional_assessment"])
                )
        elif outcome == "RECUO":
            st.warning("Condição autoral do sub-roteiro não confirmada (RECUO).")
        else:
            st.warning(f"Chamada interrompida (estado: {outcome or 'indeterminado'}).")
        if (
            not state.get("incoming")
            and state.get("outcome") == "RECUO"
            and bool((state.get("direct_script") or {}).get("completed"))
        ):
            if st.button("Reavaliar encontro sem reiniciar", key="telegram_recheck", use_container_width=True):
                try:
                    outcome = recheck_rejected_encounter(model)
                    if outcome == "ACEITE":
                        st.rerun()
                    else:
                        st.warning("Não foi encontrado aceite inequívoco no diálogo.")
                except Exception as exc:
                    st.error(f"Falha na reavaliação: {exc}")
        if st.button("Reiniciar sub-roteiro", key="telegram_retry", use_container_width=True):
            try:
                _restart_call(model)
                st.rerun()
            except Exception as exc:
                st.error(str(exc))
    elif status == "start_error":
        category = str(state.get("error_type") or "")
        safe = category in {"semantic_rejected", "director_parse_error", "invalid_speech", "model_error", "director_model_error"}
        st.error(
            f"Falha antes do envio ({category}). Nenhuma mensagem enviada."
            if safe else "Início inconclusivo. Confira o Telegram antes de repetir."
        )
        if st.button("Reiniciar chamada", key="telegram_recover", use_container_width=True):
            try:
                if state.get("resume_status") == "waiting":
                    state["status"] = "waiting"
                else:
                    _restart_call(model)
                st.rerun()
            except Exception as exc:
                st.error(str(exc))
    elif status == "reply_error":
        category = str(state.get("error_type") or "")
        safe = category in {"semantic_rejected", "director_parse_error", "invalid_speech", "model_error", "director_model_error"}
        st.error(
            f"Falha antes do envio ({category}). A linha e o histórico foram preservados."
            if safe else "Processamento interrompido. Confira se Mary já respondeu no "
            "Telegram antes de tentar novamente; um reenvio pode duplicar a fala."
        )
        if st.button("Tentar novamente a linha" if safe else "Retomar monitor após conferir Telegram",
                     key="telegram_resume_error", use_container_width=True):
            state["status"] = "active"
            st.rerun()
    if status in {"waiting", "active"}:
        _telegram_reply_monitor(model)


@st.fragment(run_every="3s")
def _telegram_reply_monitor(model: str) -> None:
    """Consulta Telegram somente com uma chamada autorizada pelo roteiro mãe."""
    state = _state()
    if state.get("status") not in {"waiting", "active"}:
        return
    st.caption("Monitor da chamada · consulta a cada 3 segundos")
    st.button("Verificar agora", key="telegram_check", use_container_width=True)
    try:
        before = str(state.get("status"))
        notice = _check_reply(model)
        after = str(_state().get("status"))
        if before != after:
            st.rerun()
        if notice.startswith(("Mensagem recebida", "Chamada recebida")):
            st.success(notice)
    except Exception as exc:
        st.error(f"Falha ao processar mensagem do Telegram: {exc}")
        if _state().get("status") in {"start_error", "reply_error"}:
            st.rerun()  # Revela o painel de recuperação; interrompe o polling.
