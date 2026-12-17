"""Read-only published story catalogue and sequential player."""
from pathlib import Path
from urllib.parse import urlsplit
import json
import base64
import html
import gspread
import streamlit as st

ROOT = Path(__file__).resolve().parent

def parse_rows(values, required):
    if not values:
        return []
    headers = [str(v).strip().upper() for v in values[0]]
    if not set(required).issubset(headers):
        raise ValueError("Colunas obrigatórias ausentes: " + ", ".join(sorted(set(required)-set(headers))))
    rows = []
    for line in values[1:]:
        if not any(str(v).strip() for v in line):
            continue
        row = dict(zip(headers, list(line)+[""]*len(headers)))
        row["ROTEIRO"] = str(row["ROTEIRO"]).strip()
        row["ORDEM"] = int(row["ORDEM"])
        if not row["ROTEIRO"] or row["ORDEM"] <= 0:
            raise ValueError("ROTEIRO e ORDEM positiva são obrigatórios.")
        rows.append(row)
    return sorted(rows, key=lambda row: row["ORDEM"])

@st.cache_data(ttl=60, show_spinner=False)
def load_publication(sheet_id, _credentials):
    book = gspread.service_account_from_dict(_credentials).open_by_key(sheet_id)
    catalog = parse_rows(book.worksheet("ROTEIROS_CATALOGO").get_all_values(),
        ("ORDEM","ROTEIRO","TITULO","SINOPSE","CAPA","INTERATIVO","FIXO"))
    try:
        fixed_values = book.worksheet("INTERACOES_FIXAS").get_all_values()
    except gspread.WorksheetNotFound:
        fixed_values = []
    scenes = parse_rows(fixed_values, ("ROTEIRO","ORDEM","INTERACAO","IMAGEM","AUDIO"))
    if len({r["ROTEIRO"] for r in catalog}) != len(catalog) or len({r["ORDEM"] for r in catalog}) != len(catalog):
        raise ValueError("Catálogo contém roteiro ou ordem duplicada.")
    if len({(r["ROTEIRO"],r["ORDEM"]) for r in scenes}) != len(scenes):
        raise ValueError("Interações fixas contêm ordens duplicadas.")
    return catalog, scenes

def enabled(value):
    return str(value).strip().upper() == "SIM"

def media(value, folders):
    value = str(value or "").strip()
    if not value:
        return None
    if urlsplit(value).scheme in ("http", "https"):
        return value
    if Path(value).name != value or "/" in value or "\\" in value:
        return None
    for folder in folders:
        path = ROOT / "assets" / folder / value
        if path.is_file():
            return str(path)
    return None

def install_scene_zoom():
    """Attach one browser-side listener to Streamlit's native fullscreen images."""
    import streamlit.components.v1 as components
    components.html(r"""<script>
(() => {
  const win = window.parent, doc = win.document;
  win.__maryZoomCleanup?.();
  let active, drag;
  const clamp = (v, limit) => Math.max(-limit, Math.min(limit, v));
  function reset() {
    if (!active) return;
    const {img, original} = active;
    Object.assign(img.style, original);
    active = drag = null;
  }
  function expanded(img) {
    if (!img?.isConnected || !img.closest('[data-testid="stImage"],.stImage')) return false;
    for (let p = img.parentElement; p && p !== doc.body; p = p.parentElement) {
      if (p.matches('[data-testid="stApp"],.stApp')) break;
      if (p.matches('dialog[open],[role="dialog"],[data-testid="stFullScreenFrame"],:fullscreen')) return true;
      if (win.getComputedStyle(p).position === 'fixed' && p.clientWidth >= win.innerWidth * .85 &&
          p.clientHeight >= win.innerHeight * .85) return true;
    }
    return false;
  }
  function draw() {
    const a = active, r = a.rect, z = a.zoom;
    a.x = clamp(a.x, r.width * (z-1)/2);
    a.y = clamp(a.y, r.height * (z-1)/2);
    const dx = r.width*(z-1)/2, dy = r.height*(z-1)/2;
    Object.assign(a.img.style, {
      transformOrigin:'center', transform:'translate('+a.x+'px,'+a.y+'px) scale('+z+')',
      clipPath:'inset('+[dy-a.y,dx+a.x,dy+a.y,dx-a.x].map(v=>v/z+'px').join(' ')+')',
      cursor:drag?'grabbing':'grab', transition:'none'
    });
  }
  function wheel(e) {
    const img = e.target.closest?.('img');
    if (!e.ctrlKey) {
      if (!active || active.img !== img || !expanded(img)) return;
      e.preventDefault();
      const unit = e.deltaMode === 1 ? 18 : e.deltaMode === 2 ? active.rect.height * .9 : 1;
      active.x -= unit * (e.shiftKey ? (e.deltaX || e.deltaY) : e.deltaX || 0);
      if (!e.shiftKey) active.y -= unit * e.deltaY;
      draw();
      return;
    }
    if (!e.deltaY) return;
    if (!expanded(img)) return;
    e.preventDefault();
    if (active?.img !== img) {
      reset();
      const original = {};
      for (const k of ['transformOrigin','transform','clipPath','cursor','transition']) original[k]=img.style[k];
      active = {img, original, rect:img.getBoundingClientRect(), zoom:1, x:0, y:0};
    }
    const a = active, r = a.rect;
    const next = Math.min(8, Math.max(1, a.zoom * (e.deltaY<0 ? 1.2 : 1/1.2)));
    if (next <= 1.00001) return reset();
    const ratio = next/a.zoom;
    a.x = ratio*a.x + (1-ratio)*(e.clientX-r.left-r.width/2);
    a.y = ratio*a.y + (1-ratio)*(e.clientY-r.top-r.height/2);
    a.zoom = next;
    draw();
  }
  const handlers = {
    wheel,
    mousedown(e) {
      if (!active || e.target !== active.img) return reset();
      if (e.button !== 0) return;
      e.preventDefault();
      drag = [e.clientX-active.x,e.clientY-active.y];
      draw();
    },
    mousemove(e) {
      if (!drag) return;
      if (!e.buttons) drag=null;
      else { active.x=e.clientX-drag[0]; active.y=e.clientY-drag[1]; }
      draw();
    },
    mouseup() { if (drag) { drag=null; draw(); } },
    dblclick(e) { if (e.target===active?.img) reset(); },
    keydown(e) { if (e.key==='Escape') reset(); },
    fullscreenchange:reset
  };
  for (const [name, fn] of Object.entries(handlers))
    doc.addEventListener(name,fn,{capture:true,passive:false});
  win.addEventListener('resize',reset);
  win.__maryZoomCleanup = () => {
    reset();
    for (const [name, fn] of Object.entries(handlers)) doc.removeEventListener(name,fn,true);
    win.removeEventListener('resize',reset);
  };
  window.addEventListener('pagehide',win.__maryZoomCleanup,{once:true});
})();
</script>""", height=0, scrolling=False)


def show_image(value):
    source = media(value, ("scenes", "covers"))
    if source:
        st.image(source, use_container_width=True)

def cover_sources(value):
    """Resolve local sibling WebM/WebP; remote URLs are used as declared."""
    value = str(value or "").strip()
    if not value:
        return None, None
    parsed = urlsplit(value)
    if parsed.scheme in ("http", "https"):
        return (value, None) if parsed.path.lower().endswith(".webm") else (None, value)
    if Path(value).name != value or "/" in value or "\\" in value:
        return None, None
    stem = Path(value).stem
    video = media(stem + ".webm", ("covers",))
    still = media(stem + ".webp", ("covers",))
    if not still and Path(value).suffix.lower() != ".webm":
        still = media(value, ("covers",))
    return video, still


def _cover_uri(source, mime):
    if urlsplit(source).scheme in ("http", "https"):
        return source
    return "data:" + mime + ";base64," + base64.b64encode(Path(source).read_bytes()).decode("ascii")


def show_cover(value, synopsis=""):
    """CSS-only flip, in the card DOM, with keyboard and touch support."""
    video, still = cover_sources(value)
    synopsis = html.escape(str(synopsis or "").strip() or "Sinopse indisponível.")
    front = ""
    if video:
        try:
            src = html.escape(_cover_uri(video, "video/webm"), quote=True)
            poster = html.escape(_cover_uri(still, "image/webp"), quote=True) if still else ""
            front = (
                f'<video autoplay muted loop playsinline preload="metadata" '
                f'poster="{poster}" src="{src}" aria-label="Capa animada do roteiro"></video>'
            )
        except (OSError, ValueError):
            pass
    if not front and still:
        try:
            suffix = Path(urlsplit(still).path).suffix.lower()
            mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}.get(suffix, "image/webp")
            src = html.escape(_cover_uri(still, mime), quote=True)
            front = f'<img src="{src}" alt="Capa do roteiro">'
        except (OSError, ValueError):
            pass
    if not front:
        front = '<div class="mary-cover-empty">Capa indisponível</div>'
    # Native checkbox maintains the local flip state without a Streamlit rerun.
    st.markdown(
        '<style>'
        '.mary-flip{position:relative;display:block;perspective:1200px;cursor:pointer;width:100%;}'
        '.mary-flip-toggle{position:absolute;width:1px;height:1px;opacity:0;}'
        '.mary-flip-inner{display:grid;width:100%;transform-style:preserve-3d;transition:transform .55s ease;}'
        '.mary-flip-toggle:checked~.mary-flip-inner{transform:rotateY(180deg);}'
        '.mary-flip-toggle:focus-visible~.mary-flip-inner{outline:2px solid #888;outline-offset:3px;}'
        '.mary-flip-front,.mary-flip-back{grid-area:1/1;min-width:0;backface-visibility:hidden;-webkit-backface-visibility:hidden;border-radius:6px;overflow:hidden;}'
        '.mary-flip-front{align-self:stretch;display:flex;flex-direction:column;justify-content:center;}'
        '.mary-flip-front video,.mary-flip-front img{display:block;width:100%;max-width:100%;height:auto;object-fit:contain;border-radius:6px;}'
        '.mary-flip-back{transform:rotateY(180deg);background:var(--secondary-background-color,rgba(127,127,127,.12));padding:1.2rem;display:flex;flex-direction:column;justify-content:center;overflow-wrap:anywhere;box-sizing:border-box;}'
        '.mary-flip-back p{white-space:pre-wrap;margin:.75rem 0;line-height:1.55;}'
        '.mary-flip-hint{display:block;text-align:center;font-size:.8rem;opacity:.72;padding:.45rem 0;}'
        '.mary-cover-empty{min-height:120px;display:grid;place-items:center;opacity:.65;}'
        '@media(prefers-reduced-motion:reduce){.mary-flip-inner{transition:none;}}'
        '</style>'
        '<label class="mary-flip"><input class="mary-flip-toggle" type="checkbox" aria-label="Alternar capa e sinopse">'
        '<span class="mary-flip-inner">'
        f'<span class="mary-flip-front">{front}<span class="mary-flip-hint">Toque para ver a sinopse ↻</span></span>'
        f'<span class="mary-flip-back"><strong>Sinopse</strong><span style="white-space:pre-wrap;margin:.75rem 0;line-height:1.55;">{synopsis}</span>'
        '<span class="mary-flip-hint">Toque para voltar à capa ↻</span></span>'
        '</span></label>',
        unsafe_allow_html=True,
    )


def render_gateway():
    """Return only in interactive mode; otherwise render and stop runtime."""
    install_scene_zoom()
    if st.session_state.get("publication_mode") == "interactive":
        if st.sidebar.button("Voltar ao catálogo", key="publication_home"):
            st.session_state.pop("publication_mode", None)
            st.rerun()
        return
    try:
        creds = st.secrets.get("GOOGLE_CREDS_JSON") or st.secrets.get("gcp_service_account") or st.secrets.get("GOOGLE_SERVICE_ACCOUNT")
        creds = json.loads(creds) if isinstance(creds, str) else dict(creds)
        if isinstance(creds.get("private_key"), str):
            creds["private_key"] = creds["private_key"].replace("\\n", "\n")
        catalog, scenes = load_publication(str(st.secrets["MARY_SHEETS_ID"]).strip(), creds)
    except Exception:
        st.error("Não foi possível carregar o catálogo. Confira a aba ROTEIROS_CATALOGO, os cabeçalhos e as credenciais da planilha.")
        if st.button("Abrir modo interativo existente"):
            st.session_state["publication_mode"] = "interactive"
            st.rerun()
        st.stop()
    grouped = {}
    for scene in scenes:
        grouped.setdefault(scene["ROTEIRO"], []).append(scene)
    if st.session_state.get("publication_mode") != "fixed":
        st.title("Mary Core 2")
        st.caption("Escolha um roteiro e como deseja vivê-lo.")
        for i, row in enumerate(catalog):
            if i % 2 == 0:
                cols = st.columns(2)
            with cols[i % 2]:
                with st.container(border=True):
                    show_cover(row["CAPA"], row["SINOPSE"])
                    st.caption(f'Capítulo {row["ORDEM"]:02d}')
                    st.subheader(row["TITULO"] or row["ROTEIRO"])
                    left, right = st.columns(2)
                    if left.button("Continuar", key=f'interactive_{i}', disabled=not enabled(row["INTERATIVO"]), use_container_width=True):
                        st.session_state.pop("publication_confirm_restart", None)
                        st.session_state.update(publication_start_script=row["ROTEIRO"],
                                                publication_action="continue", publication_mode="interactive")
                        st.rerun()
                    if right.button("Reiniciar", key=f'restart_{i}', disabled=not enabled(row["INTERATIVO"]), use_container_width=True):
                        st.session_state["publication_confirm_restart"] = row["ROTEIRO"]
                    if st.session_state.get("publication_confirm_restart") == row["ROTEIRO"]:
                        st.warning("Reiniciar arquiva a execução atual deste roteiro. Confirma?")
                        confirm, cancel = st.columns(2)
                        if confirm.button("Confirmar reinício", key=f'confirm_{i}'):
                            st.session_state.pop("publication_confirm_restart", None)
                            st.session_state.update(publication_start_script=row["ROTEIRO"],
                                                    publication_action="restart", publication_mode="interactive")
                            st.rerun()
                        if cancel.button("Cancelar", key=f'cancel_{i}'):
                            st.session_state.pop("publication_confirm_restart", None)
                            st.rerun()
                    if st.button("Ler / Ouvir", key=f'fixed_{i}', disabled=not (enabled(row["FIXO"]) and grouped.get(row["ROTEIRO"])), use_container_width=True):
                        st.session_state.update(publication_mode="fixed", publication_script=row["ROTEIRO"], publication_index=0)
                        st.rerun()
        if not catalog:
            st.info("Cadastre os roteiros no catálogo.")
            if st.button("Abrir modo interativo existente"):
                st.session_state["publication_mode"] = "interactive"
                st.rerun()
        st.stop()
    if st.button("Voltar ao catálogo", key="fixed_home"):
        st.session_state.pop("publication_mode", None)
        st.rerun()
    script = st.session_state["publication_script"]
    pos = next((i for i,r in enumerate(catalog) if r["ROTEIRO"] == script), -1)
    items = grouped.get(script, [])
    idx = st.session_state["publication_index"]
    if pos < 0 or not enabled(catalog[pos]["FIXO"]) or not 0 <= idx < len(items):
        st.warning("Interação fixa indisponível. Volte ao catálogo.")
        st.stop()
    st.title(catalog[pos]["TITULO"] or script)
    st.caption(f"Interação {idx+1} de {len(items)}")
    st.progress((idx+1)/len(items))
    scene = items[idx]
    col_image, col_text = st.columns([1, 2])
    with col_image:
        show_image(scene["IMAGEM"])
    with col_text:
        st.markdown(scene["INTERACAO"])
    audio = media(scene["AUDIO"], ("audios", "audio", "scenes"))
    if audio:
        st.audio(audio, format="audio/mp3")
    elif scene["AUDIO"]:
        st.caption("Áudio indisponível.")
    left, right = st.columns(2)
    if left.button("Anterior", disabled=idx==0):
        st.session_state["publication_index"] -= 1
        st.rerun()
    if idx+1 < len(items):
        if right.button("PROSSEGUIR", type="primary"):
            st.session_state["publication_index"] += 1
            st.rerun()
    else:
        st.success("Roteiro concluído.")
        if right.button("Voltar ao catálogo", key="fixed_end_home", type="primary"):
            for key in ("publication_mode", "publication_script", "publication_index"):
                st.session_state.pop(key, None)
            st.rerun()
    st.stop()
