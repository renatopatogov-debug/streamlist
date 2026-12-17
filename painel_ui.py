# -*- coding: utf-8 -*-
"""
Renderização do Painel do Host (/painel) e geração de QR Codes em SVG puro.
"""
import html
import urllib.parse

from pwa_assets import _PAINEL_CSS


def qr_svg(data: str) -> str | None:
    """Gera QR Code em SVG puro (sem depender de Pillow)."""
    try:
        import io
        import qrcode
        import qrcode.image.svg

        buf = io.BytesIO()
        qrcode.make(data, image_factory=qrcode.image.svg.SvgPathImage, box_size=12, border=2).save(buf)
        return buf.getvalue().decode("utf-8")
    except Exception:
        return None


def render_painel_html(
    *,
    users: list[dict],
    port: int,
    primary_ip: str,
    pairing_on: bool,
    cf_on: bool,
    cf_url: str | None = None,
    cf_status: str = "desligado",
    painel_css: str = _PAINEL_CSS,
) -> str:
    """Monta a página HTML completa do Painel do Host (/painel)."""
    cf_connecting = cf_on and not cf_url
    cf_err = cf_status[5:].strip() if isinstance(cf_status, str) and cf_status.startswith("erro:") else ""
    user_cards = []

    for u in users:
        uid = int(u["id"])
        raw_name = str(u["name"] or "")
        uname = html.escape(raw_name, quote=True)
        utok = urllib.parse.quote(str(u["token"] or ""), safe="-_.~")
        is_adm = bool(u.get("is_admin"))
        initial = html.escape((raw_name[:1] or "U").upper(), quote=True)
        seen = u.get("last_seen")
        seen_txt = html.escape(f"Visto em {seen[:16]}" if seen else "Nunca conectou", quote=True)
        badge = "<span class='u-badge adm'>Admin</span>" if is_adm else "<span class='u-badge usr'>Convidado</span>"

        cf_link = f"{cf_url}/?sk={utok}" if cf_url else None
        local_link = f"http://{primary_ip}:{port}/?sk={utok}"
        qr_target = cf_link or local_link
        svg_markup = qr_svg(qr_target) or "<div class='hint'>QR indisponível</div>"

        links_html = ""
        if cf_link:
            cf_attr = html.escape(cf_link, quote=True)
            links_html += (
                f'<div class="u-link" title="Clique para copiar link da rua" data-url="{cf_attr}" '
                f'onclick="navigator.clipboard.writeText(this.dataset.url);this.querySelector(\'.u-link-url\').textContent=\'Link copiado ✓\';">'
                f'<span class="u-link-type">☁️ Link na Rua (4G/5G)</span>'
                f'<div class="u-link-url">{cf_attr}</div></div>'
            )
        local_attr = html.escape(local_link, quote=True)
        links_html += (
            f'<div class="u-link" title="Clique para copiar link local" data-url="{local_attr}" '
            f'onclick="navigator.clipboard.writeText(this.dataset.url);this.querySelector(\'.u-link-url\').textContent=\'Link copiado ✓\';">'
            f'<span class="u-link-type">📶 Link no Wi-Fi</span>'
            f'<div class="u-link-url">{local_attr}</div></div>'
        )

        del_btn = ""
        if not is_adm:
            confirm_attr = html.escape(f"Excluir o usuário {raw_name} e todos os seus favoritos/histórico?", quote=True)
            del_btn = (
                f'<form method="POST" action="/painel/users/{uid}/delete" style="display:inline" '
                f'data-confirm="{confirm_attr}" data-title="Confirmar exclusão" data-yes="Excluir" onsubmit="return _pCfm(this);">'
                f'<button type="submit" class="ghost btn-sm btn-del">🗑️ Excluir</button></form>'
            )

        rekey_attr = html.escape(
            f"Renovar o QR de {raw_name}? Os aparelhos já conectados serão desconectados e o QR antigo deixará de funcionar.",
            quote=True,
        )
        qr_attr = html.escape(qr_target, quote=True)
        admin_cls = "admin" if is_adm else ""
        u_card = (
            f"<div class='u-card {admin_cls}'>"
            f"<div class='u-top'>"
            f"<div class='u-avatar'>{initial}</div>"
            f"<div class='u-meta'><div class='u-name' title='{uname}'>{uname} {badge}</div><div class='u-seen'>{seen_txt}</div></div>"
            f"</div>"
            f"<div class='u-links'>{links_html}</div>"
            f"<div class='qr'>{svg_markup}</div>"
            f"<div class='hint'>📷 Aponte a câmera do celular de <b>{uname}</b></div>"
            f"<div class='u-actions'>"
            f"<button class='ghost btn-sm' data-url=\"{qr_attr}\" onclick=\"navigator.clipboard.writeText(this.dataset.url);this.textContent='Copiado ✓';\">📋 Copiar Link</button>"
            f"<form method='POST' action='/painel/users/{uid}/rekey' style='display:inline' "
            f"data-confirm=\"{rekey_attr}\" data-title='Renovar QR Code' data-yes='Renovar' onsubmit=\"return _pCfm(this);\">"
            f"<button type='submit' class='ghost btn-sm' title='Regera a chave de acesso deste usuário e desloga aparelhos antigos'>🔄 Renovar QR</button></form>"
            f"{del_btn}"
            f"</div>"
            f"</div>"
        )
        user_cards.append(u_card)

    btn = (
        "<button class='ghost' onclick=\"fetch('/painel/toggle',{method:'POST'}).then(r=>r.json()).then(()=>location.reload())\">"
        + ("Destrancar servidor" if pairing_on else "Trancar (só pareados)")
        + "</button>"
    )
    if pairing_on:
        badge_lock = "<span class='badge off'>🔒 Trancado · só pareados</span>"
    elif cf_on:
        badge_lock = ("<span class='badge on' title='Qualquer pessoa com o link do túnel entra como convidado'>"
                      "⚠️ Aberto · túnel exposto à internet</span>")
    else:
        badge_lock = "<span class='badge cf-off'>🔓 Aberto na rede local</span>"
    cf_cls = "ghost" if cf_on else ""
    cf_btn = (
        f"<button class='{cf_cls}' onclick=\"this.disabled=true;this.textContent='Aguarde…';fetch('/painel/tunnel/toggle',{{method:'POST'}}).then(r=>r.json()).then(()=>location.reload())\">"
        + ("Desligar Túnel" if cf_on else "☁️ Ligar Túnel Cloudflare (4G/5G)")
        + "</button>"
    )
    cf_badge = (
        "<span class='badge cf-on'>☁️ Túnel Ativo</span>"
        if cf_url
        else (
            "<span class='badge cf-on'><span class='spin' style='width:10px;height:10px;border-width:1.5px;margin-right:5px'></span>Conectando…</span>"
            if cf_on
            else (
                f"<span class='badge on' title='{html.escape(cf_err, quote=True)}'>⚠️ Falha no túnel</span>"
                if cf_err
                else "<span class='badge cf-off'>Desligado</span>"
            )
        )
    )
    cf_desc = (
        f"Erro ao conectar: <b>{html.escape(cf_err)}</b>"
        if cf_err and not cf_on
        else "Gera link HTTPS (trycloudflare.com). Ao ligar, a fechadura é trancada automaticamente (só entra quem escaneou o QR) e os QR Codes passam a usar a URL da rua."
    )

    poll_script = (
        "<script>setInterval(()=>{fetch('/api/tunnel/status').then(r=>r.json()).then(d=>{if(d.url||!d.active)location.reload()}).catch(()=>{})},1200);</script>"
        if cf_connecting
        else ""
    )

    cfm_html = (
        "<div class='pcfm-ov' id='painel-cfm' role='alertdialog' aria-modal='true' aria-labelledby='pcfm-t'>"
        "<div class='pcfm-box'><div class='ctrl-title' id='pcfm-t'>Confirmar exclusão</div>"
        "<p class='pcfm-msg' id='pcfm-m'></p>"
        "<div class='pcfm-act'><button type='button' class='ghost btn-sm' id='pcfm-no'>Cancelar</button>"
        "<button type='button' class='btn-sm btn-del' id='pcfm-yes'>Excluir</button></div></div></div>"
        "<script>(function(){var f=null,ov=document.getElementById('painel-cfm'),m=document.getElementById('pcfm-m'),"
        "no=document.getElementById('pcfm-no'),yes=document.getElementById('pcfm-yes'),tt=document.getElementById('pcfm-t');"
        "window._pCfm=function(frm){if(frm.dataset.ok==='1'){frm.dataset.ok='';return true;}f=frm;m.textContent=frm.dataset.confirm||'Confirmar?';tt.textContent=frm.dataset.title||'Confirmar';yes.textContent=frm.dataset.yes||'Confirmar';ov.classList.add('open');no.focus();return false;};"
        "function cl(){ov.classList.remove('open');f=null;}no.onclick=cl;ov.onclick=function(e){if(e.target===ov)cl();};"
        "document.addEventListener('keydown',function(e){if(e.key==='Escape'&&ov.classList.contains('open'))cl();});"
        "yes.onclick=function(){if(!f)return;var t=f;t.dataset.ok='1';cl();t.submit();};})();</script>"
    )

    return (
        "<!doctype html><html lang='pt-BR'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>StremMusic · Painel do Host</title><style>" + painel_css + "</style></head><body>"
        "<div class='wrap'>"
        "<div class='top'>"
        "<div class='brand'><div class='logo'>▶</div><div><h1>Strem<span>Music</span> · Host</h1>"
        "<p class='sub'>Painel de gerenciamento de usuários, conexões e QR Codes</p></div></div>"
        f"<a class='btn-open' href='http://127.0.0.1:{port}/'>↗ Abrir Player no PC</a>"
        "</div>"
        "<div class='controls-grid'>"
        "<div class='ctrl-card'>"
        "<div><div class='ctrl-head'><span class='ctrl-title'>Acesso na Rua (Cloudflare 4G/5G)</span>" + cf_badge + "</div>"
        "<p class='ctrl-desc'>" + cf_desc + "</p></div>"
        "<div class='ctrl-foot'>" + cf_btn + "</div>"
        "</div>"
        "<div class='ctrl-card'>"
        "<div><div class='ctrl-head'><span class='ctrl-title'>Fechadura de Segurança</span>" + badge_lock + "</div>"
        "<p class='ctrl-desc'>Quando trancado, apenas dispositivos que escanearam o QR Code de um dos usuários cadastrados conseguem acessar.</p></div>"
        "<div class='ctrl-foot'>" + btn + "</div></div>"
        "</div>"
        "<div class='users-box'>"
        "<div class='users-head'>"
        "<div><div class='ctrl-title'>👥 Usuários & Perfis (Logins com QR Code Exclusivo)</div>"
        "<p class='ctrl-desc' style='margin-top:2px'>Cada usuário tem seu próprio login. Os favoritos, histórico e playlists são separados para cada pessoa.</p></div>"
        "<form method='POST' action='/painel/users' class='user-add-form'>"
        "<input name='name' placeholder='Nome do amigo / cômodo…' maxlength='35' required autocomplete='off'>"
        "<button type='submit'>＋ Criar Novo Login &amp; QR Code</button>"
        "</form>"
        "</div>"
        "<div class='users-grid'>" + "".join(user_cards) + "</div>"
        "</div>"
        "<div class='foot'>"
        f"<span>Player no PC: <a href='http://127.0.0.1:{port}/'>http://127.0.0.1:{port}/</a></span>"
        "<span>Para instalar o PWA: abra a câmera no celular, escaneie o QR Code e toque em <b>Adicionar à tela inicial</b></span>"
        "</div>"
        "</div>" + cfm_html + poll_script + "</body></html>"
    )
