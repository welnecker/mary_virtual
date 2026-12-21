"""Mary Studio — private, independent Streamlit editorial application."""
from __future__ import annotations

import os
import sys
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "mary2"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import streamlit as st
from access_gate import password_fingerprint, password_matches
from token_usage import begin_turn, budget_status
from studio_core import (
    CHANNELS, CONTEXT_FIELDS, CONTROLS, HEADERS, VARIANT_HEADERS, advance,
    approve_variant, check_plan, dump_project, new_project, restore_project,
    review_ok, set_parts, sheet_row, tsv, variant_rows, validate_parts, required_channels,
)
from studio_generation import Generator

st.set_page_config(page_title="Mary Studio", page_icon="🎬", layout="wide")


def secret(name, default=""):
    try:
        return str(st.secrets.get(name, os.environ.get(name, default)) or "")
    except Exception:
        return str(os.environ.get(name, default) or "")


def access():
    password = secret("MARY_STUDIO_ACCESS_PASSWORD") or secret("MARY_ACCESS_PASSWORD")
    if not password:
        st.error("Configure MARY_STUDIO_ACCESS_PASSWORD (ou MARY_ACCESS_PASSWORD) nos Secrets.")
        st.stop()
    fingerprint = password_fingerprint(password)
    if st.session_state.get("studio_auth") == fingerprint:
        if st.sidebar.button("Sair"):
            st.session_state.clear()
            st.rerun()
        return
    st.title("Mary Studio")
    if st.session_state.get("studio_attempts", 0) >= 5:
        st.error("Limite de tentativas nesta sessão.")
        st.stop()
    with st.form("login", clear_on_submit=True):
        candidate = st.text_input("Senha", type="password")
        submitted = st.form_submit_button("Entrar", type="primary")
    if submitted:
        if password_matches(candidate, password):
            st.session_state.studio_auth = fingerprint
            st.session_state.studio_attempts = 0
            st.rerun()
        st.session_state.studio_attempts = st.session_state.get("studio_attempts", 0) + 1
        st.error("Senha incorreta.")
    st.stop()


access()
if "project" not in st.session_state:
    st.session_state.project = new_project()
    st.session_state.widget_revision = 0
    st.session_state.usage_events = []
    st.session_state.run_id = uuid4().hex
p = st.session_state.project
p.setdefault("required_channels", dict.fromkeys(CHANNELS, True))
rev = st.session_state.widget_revision


def refresh():
    st.session_state.widget_revision += 1
    st.rerun()


def field(label, value, key, **kwargs):
    return st.text_area(label, value=value, key=f"{rev}_{key}", **kwargs)


def run(operation):
    if not api_key or not model:
        st.error("Configure OPENROUTER_API_KEY e informe um modelo.")
        return False
    events = st.session_state.usage_events
    begin_turn(sink=events.append, run_id=st.session_state.run_id, seq=len(events)+1,
               chapter_id=p["script"], line_order=p["order"], guard=True)
    try:
        with st.spinner("Processando…"):
            operation()
        st.session_state.last_budget = budget_status()
        return True
    except Exception as exc:
        # Do not expose credentials, request headers or the provider's raw response.
        st.error("Operação não concluída. O rascunho anterior foi preservado.")
        if isinstance(exc, ValueError):
            st.caption(str(exc)[:220])
        else:
            st.caption(type(exc).__name__ + " — verifique os modelos, o orçamento e a conexão.")
        return False


st.title("Mary Studio")
st.caption("Criação editorial · contexto, produção, revisão e exportação")
with st.sidebar:
    st.subheader("Projeto")
    backup_slot = st.empty()
    upload = st.file_uploader("Abrir projeto salvo", type="json")
    if st.button("Carregar arquivo", disabled=upload is None):
        try:
            new = restore_project(upload.getvalue().decode("utf-8"))
            st.session_state.project = new
            refresh()
        except (ValueError, UnicodeError, TypeError):
            st.error("Não foi possível abrir o projeto.")
    if st.button("Novo projeto", help="Salve o atual antes de iniciar outro."):
        st.session_state.project = new_project()
        refresh()
    st.divider()
    st.subheader("Modelos")
    api_key = secret("OPENROUTER_API_KEY")
    model = st.text_input("Redator", secret("MARY_STUDIO_MODEL") or secret("MARY_DEFAULT_MODEL", "deepseek/deepseek-v4.1-flash-1017"))
    director_model = st.text_input("Diretor", secret("MARY_DIRECTOR_MODEL") or model)
    fallback = st.text_input("Modelo alternativo", secret("MARY_FALLBACK_MODEL"))
    temperature = st.slider("Temperatura", 0.0, 1.2, 0.8, 0.05)
    st.caption("OpenRouter configurado." if api_key else "Chave OpenRouter ausente.")
    st.caption(f"{len(st.session_state.usage_events)} registros de uso nesta sessão.")
    if st.session_state.usage_events:
        import json
        st.download_button("Exportar auditoria de uso", json.dumps(st.session_state.usage_events, default=str,
                           ensure_ascii=False, indent=2), "studio_usage.json", "application/json")

g = Generator(api_key, model.strip(), director_model.strip(), fallback.strip() or None, temperature)
a, b, c = st.columns([3, 2, 1])
p["script"] = a.text_input("Roteiro", p["script"], key=f"{rev}_script")
p["route"] = b.text_input("Rota editorial", p["route"], key=f"{rev}_route")
p["order"] = c.number_input("Ordem", min_value=1, step=1, value=int(p["order"]), key=f"{rev}_order")

with st.expander("Subsídios narrativos", expanded=not bool(p["context"]["instant_memory"])):
    for k, label in CONTEXT_FIELDS.items():
        p["context"][k] = field(label + (" (pontual)" if k in ("permanent_memory", "physical_memory") else ""),
                                p["context"][k], k, height=105)
        if k in ("permanent_memory", "physical_memory"):
            p["include_memory"][k] = st.checkbox("Incluir nesta linha", value=p["include_memory"][k],
                                                  key=f"{rev}_include_{k}")
    st.caption("As memórias permanentes permanecem no projeto; marque a inclusão quando forem pertinentes.")
with st.expander("Controles autorais e campos complementares"):
    for k, i in CONTROLS.items():
        p["controls"][k] = st.text_input(HEADERS[i], p["controls"].get(k, ""), key=f"{rev}_ctl_{k}")

p["brief"] = field("Descreva o que acontece", p["brief"], "brief", height=170,
                   placeholder="Personagens, local, vestimenta, emoções, objetivo, ação e diálogos pretendidos.")

st.caption("Por padrão, cada interação contém descrição, pensamento e falas. Desmarque apenas quando quiser omitir um segmento.")
channel_cols = st.columns(3)
for col, key, label in zip(channel_cols, CHANNELS, ("Descrição", "Pensamento", "Falas")):
    p["required_channels"][key] = col.checkbox(label, value=required_channels(p)[key],
                                                key=f"{rev}_required_{key}")

def generate():
    from copy import deepcopy
    draft = deepcopy(p)
    draft["plan"] = g.plan(draft)
    scene = g.scene(draft)
    draft["parts"].update(scene)
    draft["parts"]["speech"] = ""
    # Retain the last successful descriptive pass separately if verbal generation fails.
    # The active draft is not overwritten until the author recovers it or generation succeeds.
    p["pending_scene"] = {"plan": deepcopy(draft["plan"]), "parts": deepcopy(draft["parts"])}
    draft["parts"]["speech"] = g.speech(draft)
    validate_parts(draft)
    set_parts(p, draft["parts"])
    p["plan"] = draft["plan"]
    p["review"] = p["next_context"] = None
    p.pop("pending_scene", None)


if st.button("Gerar interação completa", type="primary", use_container_width=True,
             disabled=not p["brief"].strip() or not p["script"].strip() or not any(required_channels(p).values())):
    if run(generate):
        refresh()

if p.get("pending_scene"):
    pending = p["pending_scene"]
    try:
        check_plan({**p, "plan": pending["plan"]})
        st.info("Uma descrição e um pensamento desta geração foram preservados separadamente. "
                "Você pode recuperá-los e refazer somente as falas.")
        if st.button("Recuperar cena e pensamento pendentes"):
            set_parts(p, pending["parts"])
            p["plan"] = pending["plan"]
            p["review"] = p["next_context"] = None
            p.pop("pending_scene", None)
            refresh()
    except ValueError:
        st.caption("A cena pendente pertence a outros subsídios ou a outra linha. Gere novamente.")

if p["plan"]:
    with st.expander("Plano interno de geração (somente leitura)"):
        st.json({k: v for k, v in p["plan"].items() if k != "input_digest"})
    try:
        check_plan(p)
        valid_input = True
    except ValueError as exc:
        valid_input = False
        st.warning(str(exc))
    st.subheader("Revisão dos segmentos")
    labels = {"action": "Descrição-guia", "thought": "Pensamento-guia", "speech": "Fala-guia"}
    # Gather all manual edits before processing any button, so a regeneration cannot overwrite other changes.
    edits, redo, feedback = {}, {}, {}
    for key in CHANNELS:
        edits[key] = field(labels[key], p["parts"][key], "part_" + key, height=140 if key != "speech" else 220)
        a, b = st.columns([4, 1])
        feedback[key] = a.text_input("Orientação para refazer (opcional)", key=f"{rev}_feedback_{key}")
        redo[key] = b.button("Refazer", key=f"regen_{key}", disabled=not valid_input or not required_channels(p)[key])
    set_parts(p, edits)
    for key in CHANNELS:
        if redo[key]:
            def regenerate(target=key):
                revised = dict(p["parts"])
                if target == "speech":
                    revised[target] = g.speech(p, feedback[target])
                else:
                    revised.update(g.scene(p, (target,), feedback[target]))
                set_parts(p, revised)
            if run(regenerate):
                refresh()
    if p["versions"]:
        with st.expander("Histórico de versões desta linha"):
            index = st.selectbox("Versão anterior", range(len(p["versions"])), format_func=lambda n: f"Versão {n+1}")
            st.json(p["versions"][index])
            if st.button("Restaurar versão"):
                set_parts(p, p["versions"][index])
                refresh()

    st.subheader("Prévia")
    for key in CHANNELS:
        if p["parts"][key]:
            if key == "action":
                st.markdown("**" + p["parts"][key] + "**")
            elif key == "thought":
                st.markdown("💭 *" + p["parts"][key] + "*")
            else:
                st.text(p["parts"][key])

    if st.button("Validar interação", disabled=not valid_input or not any(p["parts"].values())):
        p["review"] = None
        p["next_context"] = None
        run(lambda: p.update(review=g.review(p)))
    if p["review"]:
        if review_ok(p):
            st.success("Validação semântica e editorial aprovada. Revise antes de publicar.")
        else:
            st.warning("Validação reprovada ou desatualizada.")
        for reason in p["review"]["reasons"]:
            if reason:
                st.write(reason)
    if review_ok(p):
        st.download_button("Baixar linha A:T (TSV)", tsv([sheet_row(p)]), "linha.tsv",
                           "text/tab-separated-values")
        st.text_area("Linha formatada para copiar", tsv([sheet_row(p)]), height=110,
                     key=f"{rev}_export_{p['review']['digest']}")
        st.caption("Exportação no formato atual de guias. O Mary Core 2 ainda poderá chamar a LLM.")
        if st.button("Salvar como variante aprovada"):
            try:
                approve_variant(p)
                st.success("Variante salva no projeto, agrupada com os três segmentos compatíveis.")
            except ValueError as exc:
                st.warning(str(exc))
        if st.button("Preparar contexto da próxima linha"):
            if run(lambda: p.update(next_context=g.summarize(p))):
                refresh()
        if p["next_context"]:
            st.subheader("Contexto sugerido para a próxima linha")
            next_context = {k: field(CONTEXT_FIELDS[k], v, "next_" + k, height=150)
                            for k, v in p["next_context"].items()}
            if st.button("Aprovar linha e avançar", type="primary"):
                try:
                    advance(p, next_context)
                    refresh()
                except ValueError as exc:
                    st.error(str(exc))

st.divider()
st.subheader("Conteúdo aprovado")
st.caption(f"{len(p['history'])} linhas · {len(p['variants'])} variantes agrupadas")
if p["history"]:
    st.dataframe([{"Roteiro": h["script"], "Rota": h["route"], "Ordem": h["order"]} for h in p["history"]],
                 use_container_width=True, hide_index=True)
    st.download_button("Exportar linhas aprovadas A:T", tsv([HEADERS] + [h["row"] for h in p["history"]]),
                       "MINHA_SUGESTAO.tsv", "text/tab-separated-values")
if p["variants"]:
    st.download_button("Exportar variantes aprovadas", tsv([VARIANT_HEADERS] + variant_rows(p)),
                       "NARRATIVE_VARIANTS.tsv", "text/tab-separated-values")
st.caption("Dados mantidos na sessão; baixe o projeto JSON para conservar o trabalho entre sessões. Nenhuma gravação direta no Sheets.")

backup_slot.download_button("Salvar projeto JSON", dump_project(p), "mary_studio_projeto.json", "application/json")
