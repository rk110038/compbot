"""Playwright-driven web form entry.

Deliberately honest automation: no CAPTCHA solving, no stealth/bot-detection evasion, no social media logins.
Anything that needs those is handed to the manual queue with a reason.
"""
from __future__ import annotations

import base64
import html
import json
import logging
import os
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from .. import llm, websearch
from ..analyse import ACCOUNT_URL_RE, SOCIAL_DOMAINS, registrable_domain
from ..config import get_config
from ..netguard import guarded_client, is_public_url
from .forms import (
    PROFILE_KEYS,
    THIRD_PARTY_RE,
    Action,
    Ctx,
    Field,
    apply_llm_action,
    choose_option,
    clean_label,
    find_automation_clause,
    is_placeholder_option,
    looks_like_question,
    normalise,
    plan_form,
)

log = logging.getLogger("compbot.browser")


@dataclass
class AttemptResult:
    result: str               # entered | unverified | dry_run_ok | failed | captcha | blocked | tc_blocked | needs_input | closed | error
    message: str = ""
    details: dict = field(default_factory=dict)
    screenshot_before: str | None = None
    screenshot_after: str | None = None
    final_url: str | None = None


# --------------------------------------------------------------------------- page scripts

JS_HELPERS = r"""
const __cbVis = (el) => {
  if (!el || !el.getBoundingClientRect) return false;
  const s = getComputedStyle(el);
  if (s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity || '1') < 0.05) return false;
  // A box that draws nothing itself (display: contents, e.g. a label round a hidden radio button) shows its children.
  if (s.display === 'contents') return Array.from(el.children || []).some(__cbVis);
  let r = el.getBoundingClientRect();
  if (r.width < 2 || r.height < 2) {
    // An inline link wrapped round a block ("<a><div class=button>TAP TO ENTER</div></a>") has an empty box of its
    // own: what you see and click is the child.
    const kid = Array.from(el.children || []).find(c => { const cr = c.getBoundingClientRect(); return cr.width >= 2 && cr.height >= 2; });
    if (!kid || s.display !== 'inline') return false;
    r = kid.getBoundingClientRect();
  }
  if (r.right + window.scrollX < 0 || r.bottom + window.scrollY < 0) return false;
  let clipX = s.position !== 'fixed', clipY = clipX;
  let p = el.parentElement;
  while (p && p !== document.body) {
    const ps = getComputedStyle(p);
    if (ps.display === 'none' || ps.visibility === 'hidden' || parseFloat(ps.opacity || '1') < 0.05) return false;
    if (clipX || clipY) {
      // Cut off by an overflow:hidden box, e.g. the other slides of a carousel quiz (or a collapsed panel).
      const cx = clipX && /hidden|clip/.test(ps.overflowX), cy = clipY && /hidden|clip/.test(ps.overflowY);
      if (cx || cy) {
        const pr = p.getBoundingClientRect();
        if (cx && (r.right <= pr.left + 1 || r.left >= pr.right - 1)) return false;
        if (cy && (r.bottom <= pr.top + 1 || r.top >= pr.bottom - 1)) return false;
      }
      if (ps.position === 'fixed') clipX = clipY = false;
      // Inside a panel you scroll down (a Microsoft Forms card): what's below its fold is reached by scrolling, not
      // hidden. Sideways scrolling isn't let off: that's how carousels keep their other slides out of view.
      if (/auto|scroll/.test(ps.overflowY) && p.scrollHeight > p.clientHeight + 4) clipY = false;
    }
    p = p.parentElement;
  }
  return true;
};
const __cbTxt = (el) => (el ? (el.innerText || el.textContent || '') : '').replace(/\s+/g, ' ').trim();
// Whether a field compbot filled is still on screen. A radio button or tick box drawn by the site (SurveyMonkey) hides
// the real input: its option's row is what you see.
const __cbShown = (e) => {
  if (!e) return false;
  if (__cbVis(e) || (e.labels && Array.from(e.labels).some(__cbVis)) || __cbVis(e.closest('label')) || __cbVis(e.parentElement)) return true;
  if ((e.type === 'radio' || e.type === 'checkbox') && e.name) {
    const scope = e.form || e.getRootNode();
    return Array.from(scope.querySelectorAll('input')).filter(x => x.name === e.name).some(x =>
      (x.labels && Array.from(x.labels).some(__cbVis)) || __cbVis(x.closest('li, [class*=option i], [class*=choice i], [class*=answer i]')));
  }
  return false;
};
// Web-component widgets (e.g. Viral Loops' <form-widget>) keep their buttons and entry form inside an open shadow
// root, which document.querySelectorAll can't see. These search inside shadow roots too.
const __cbAll = (root, sel) => {
  const out = Array.from(root.querySelectorAll(sel));
  const walk = r => { for (const h of r.querySelectorAll('*')) if (h.shadowRoot) { out.push(...h.shadowRoot.querySelectorAll(sel)); walk(h.shadowRoot); } };
  walk(root);
  return out;
};
const __cbOne = (sel) => document.querySelector(sel) || __cbAll(document, sel)[0] || null;
// closest() that carries on outside the shadow root, through its host element.
const __cbClosest = (el, sel) => { while (el) { const c = el.closest(sel); if (c) return c; const r = el.getRootNode(); el = r && r.host; } return null; };
const __cbContains = (box, el) => { while (el) { if (box.contains(el)) return true; const r = el.getRootNode(); el = r && r.host; } return false; };
const __cbById = (el, id) => { const r = el && el.getRootNode && el.getRootNode(); return (r && r.getElementById && r.getElementById(id)) || document.getElementById(id); };
"""

JS_EXTRACT = "(prefix) => {\n" + JS_HELPERS + r"""
  const vis = __cbVis, txt = __cbTxt;
  const labelFor = (el) => {
    let t = '';
    if (el.labels && el.labels.length) t = Array.from(el.labels).map(txt).join(' ');
    if (!t) { const lb = el.getAttribute('aria-labelledby'); if (lb) t = lb.split(/\s+/).map(id => txt(__cbById(el, id))).join(' '); }
    if (!t) { const c = el.closest('label'); if (c) t = txt(c); }
    if (!t) {
      let prev = el.previousElementSibling, hops = 0;
      while (prev && hops < 3 && !t) {
        // The box before this one (Johansens' Title list before First name): its words belong to it, not to us.
        if (prev.matches('input, select, textarea, button')) break;
        const pt = txt(prev);
        if (pt && pt.length < 200 && !prev.querySelector('input,select,textarea')) t = pt;
        prev = prev.previousElementSibling; hops++;
      }
    }
    if (!t && !el.getAttribute('placeholder') && !el.getAttribute('aria-label')) {
      // Contact Form 7 (Love It!): <p>Your Name</p><p><span class="wpcf7-form-control-wrap"><input></span></p>. The words
      // sit beside a wrapper that holds only this box: before it, or after it for a tick box.
      const own = el.tagName === 'SELECT' ? txt(el) : '';
      const after = el.type === 'checkbox' || el.type === 'radio';
      let n = el;
      for (let i = 0; i < 5 && n.parentElement && !t; i++) {
        const p = n.parentElement;
        if (p === document.body || p.tagName === 'FORM' || p.querySelectorAll('input:not([type=hidden]), select, textarea').length > 1) break;
        const inner = txt(p).replace(own, '').trim();
        if (inner) { if (inner.length < 150) t = inner; break; }
        const sib = after ? p.nextElementSibling : p.previousElementSibling;
        if (sib && !sib.matches('input, select, textarea, button') && !sib.querySelector('input,select,textarea,button')) {
          const st = txt(sib);
          if (st && st.length < 400) t = st;
        }
        n = p;
      }
    }
    if (!t && el.parentElement) { const pt = txt(el.parentElement).replace(el.tagName === 'SELECT' ? txt(el) : '', '').trim(); if (pt.length < 150) t = pt; }
    return t.slice(0, 300);
  };
  const ctxText = (el) => { const up = n => n.parentElement || (n.getRootNode && n.getRootNode().host) || null; let n = up(el); for (let i = 0; i < 4 && n; i++) { const t = txt(n); if (t.length > 40) return t.slice(0, 400); n = up(n); } return ''; };
  // Contact Form 7's acceptance boxes keep the form's submit button disabled until they're ticked (unless "optional").
  // Zoho Forms puts a hidden "Required" after the label ("Phone * Required"), so its asterisk isn't at the end;
  // Mailchimp marks required boxes with class="required" (Total Golf Discount's phone number).
  const isReq = (el, label) => el.required || el.getAttribute('aria-required') === 'true' || /\*\s*$|\(required\)|\*\s*required\s*$/i.test(label || '') || (el.type === 'checkbox' && !!el.closest('.wpcf7-acceptance:not(.optional)')) || /(^|\s)required(\s|$)/.test(typeof el.className === 'string' ? el.className : '');
  const CHROME = 'header, nav, footer, [role=banner], [role=navigation], [role=contentinfo], [role=search], #footer, .footer, [id*=site-footer i], [class*=site-footer i], [class*=page-footer i], [id*=page-footer i]';
  const choiceVis = (el) => vis(el) || (el.labels && Array.from(el.labels).some(vis)) || vis(el.closest('label')) || vis(el.parentElement);
  let counter = 0;
  const all = __cbAll(document, '[data-cb-idx]').map(e => e.getAttribute('data-cb-idx'));
  for (const a of all) { const n = parseInt(String(a).split('_').pop(), 10); if (!isNaN(n) && n >= counter) counter = n + 1; }
  const forms = __cbAll(document, 'form');
  const roots = forms.concat([document.body]);
  const out = [];
  for (const root of roots) {
    if (!root) continue;
    const fields = [], groups = {};
    for (const el of __cbAll(root, 'input, select, textarea')) {
      if (root === document.body && el.form) continue;
      // Without a <form> to go by, the site's header search box and footer newsletter aren't part of the entry.
      if (root === document.body && __cbClosest(el, CHROME)) continue;
      const type = (el.tagName === 'INPUT' ? (el.getAttribute('type') || 'text') : el.tagName).toLowerCase();
      if (['hidden', 'submit', 'button', 'image', 'reset'].includes(type)) continue;
      // A date picker's box is read-only: you pick from its calendar (Brains' flatpickr date of birth). compbot sets
      // the date through the picker itself.
      const fpk = el._flatpickr || (el.previousElementSibling && el.previousElementSibling._flatpickr) || null;
      const picker = el.readOnly && type === 'text' && !el.disabled && !!(fpk || /flatpickr|datepicker|date-picker|hasDatepicker|pikaday/i.test(typeof el.className === 'string' ? el.className : ''));
      if (el.disabled || (el.readOnly && !picker)) continue;
      const choice = type === 'radio' || type === 'checkbox';
      if (choice ? !choiceVis(el) : !vis(el)) continue;
      let idx = el.getAttribute('data-cb-idx');
      if (!idx) { idx = prefix + (counter++); el.setAttribute('data-cb-idx', idx); }
      // Radix's tick box (TaylorMade): the <button role="checkbox"> before it is what you click and what holds the
      // state; this hidden input only carries the value to the form. Ticking the input left the button unticked.
      const twin = type === 'checkbox' && el.getAttribute('aria-hidden') === 'true' && el.previousElementSibling &&
        el.previousElementSibling.matches('button[role=checkbox]') ? el.previousElementSibling : null;
      if (twin) twin.setAttribute('data-cb-idx', idx);
      const label = (twin && labelFor(twin)) || labelFor(el);
      if (type === 'radio') {
        const key = el.name || idx;
        if (!groups[key]) {
          let gl = '';
          const rg = el.closest('[role=radiogroup]');
          if (rg) { gl = rg.getAttribute('aria-label') || ''; const lb = rg.getAttribute('aria-labelledby'); if (!gl && lb) gl = lb.split(/\s+/).map(id => txt(__cbById(rg, id))).join(' ').trim(); }
          if (!gl) {
            // The smallest container holding just this group: use its own question label, not an option label.
            // Doctor Who Magazine puts each option's <label> (no "for") in the table cell beside its radio, and the
            // question just above the options' table.
            const isOptionLabel = l => l.querySelector('input') || (l.htmlFor && (__cbById(l, l.htmlFor) || {}).type === 'radio') || (l.closest('label') && l.closest('label').querySelector('input[type=radio]')) || (() => { const row = l.closest('tr, li') || l.parentElement; return !!(row && row.querySelectorAll('input[type=radio]').length === 1); })();
            let n = el.parentElement;
            for (let i = 0; i < 9 && n; i++) {
              const rs = Array.from(n.querySelectorAll('input[type=radio]'));
              if (rs.length > 1 && rs.every(r => r.name === el.name)) {
                const optTexts = new Set(rs.map(r => String(r.value || '').replace(/\s+/g, ' ').trim().toLowerCase()).filter(Boolean));
                const lab = Array.from(n.querySelectorAll('legend, label, [class*=label i]')).find(l => !isOptionLabel(l) && !l.querySelector('input[type=radio]') && txt(l) && !optTexts.has(txt(l).toLowerCase()));
                if (lab) { gl = txt(lab); break; }
                let prev = n.previousElementSibling;
                if (prev && txt(prev) && txt(prev).length < 300 && !prev.querySelector('input,select,textarea')) { gl = txt(prev); break; }
              }
              if (n.querySelectorAll('input[type=radio]').length && Array.from(n.querySelectorAll('input[type=radio]')).some(r => r.name !== el.name)) break;
              n = n.parentElement;
            }
          }
          if (!gl) {
            const fs = el.closest('fieldset');
            if (fs && Array.from(fs.querySelectorAll('input')).every(r => r.type === 'radio' && r.name === el.name)) {
              const lg = fs.querySelector('legend'); if (lg) gl = txt(lg);
            }
          }
          if (!gl) {
            let n = el.parentElement;
            for (let i = 0; i < 6 && n; i++) {
              const rs = Array.from(n.querySelectorAll('input[type=radio]'));
              if (rs.length > 1 && rs.every(r => r.name === el.name)) {
                const pt = txt(n.previousElementSibling);
                gl = (pt && pt.length < 300) ? pt : txt(n).slice(0, 300);
                break;
              }
              n = n.parentElement;
            }
          }
          groups[key] = {idx, tag: 'radio', type: 'radio', name: el.name || '', id: el.id || '', label: gl,
            placeholder: '', autocomplete: '', aria: el.getAttribute('aria-label') || '', required: false,
            options: [], context: ctxText(el), maxlength: null, checked: false};
          fields.push(groups[key]);
        }
        groups[key].options.push({value: el.value, text: label || el.value, idx});
        if (isReq(el, groups[key].label)) groups[key].required = true;
        if (el.checked) groups[key].checked = true;
        continue;
      }
      const f = {idx, tag: el.tagName.toLowerCase(), type: fpk && picker ? 'date' : type, name: el.name || '', id: el.id || '', label,
        placeholder: el.getAttribute('placeholder') || '', autocomplete: el.getAttribute('autocomplete') || '',
        aria: el.getAttribute('aria-label') || '', required: isReq(el, label), options: [], context: ctxText(el),
        maxlength: el.maxLength > 0 ? el.maxLength : null, checked: twin ? twin.getAttribute('aria-checked') === 'true' : !!el.checked, picker};
      if (twin && !f.required) f.required = twin.getAttribute('aria-required') === 'true' || twin.required;
      if (type === 'checkbox' && el.name) {
        // A group of checkboxes ("What are you interested in? [ ] MTB [ ] Moto"): use the group's own question.
        const same = Array.from(el.getRootNode().querySelectorAll('input[type=checkbox]')).filter(c => c.name === el.name);
        if (same.length > 1) {
          let n = el.parentElement, q = '';
          for (let i = 0; i < 6 && n && !q; i++) {
            const inside = Array.from(n.querySelectorAll('input[type=checkbox]'));
            if (inside.length >= same.length && inside.every(c => c.name === el.name)) {
              const lab = Array.from(n.querySelectorAll('legend, [class*=label i], p, h3, h4, label')).find(l => !l.querySelector('input') && !(l.closest('label') && l.closest('label').querySelector('input')) && txt(l));
              const prev = n.previousElementSibling;
              q = lab ? txt(lab) : (prev && txt(prev).length < 300 && !prev.querySelector('input') ? txt(prev) : '');
            }
            n = n.parentElement;
          }
          if (!q) { let p = el.closest('label') || el; for (let i = 0; i < 6 && p && !q; i++) { p = p.previousElementSibling; if (p && !p.querySelector('input') && txt(p)) q = txt(p); } }
          if (q) f.context = q.slice(0, 300);
        }
      }
      if (el.tagName === 'SELECT') {
        f.options = Array.from(el.options).map(o => ({value: o.value, text: (o.text || '').trim()}));
        // A list's own first, empty choice ("Day *", "Month *", "Country *") names it, like a placeholder does.
        if (!f.placeholder && el.options.length && !el.options[0].value && (el.options[0].text || '').trim().length < 40)
          f.placeholder = el.options[0].text.trim();
      }
      fields.push(f);
    }
    // ARIA choice widgets aren't <input>s: Google Forms draws its tick boxes and radio buttons as
    // div[role=checkbox] / div[role=radio] under the question's [role=heading].
    const ariaGroups = new Map();
    for (const el of __cbAll(root, '[role=radio], [role=checkbox]')) {
      if (el.matches('input') || el.querySelector('input:not([type=hidden])')) continue;
      const lab = el.closest('label');
      if (lab && lab.querySelector('input:not([type=hidden])')) continue;  // a styled stand-in for a real <input> already read above
      if (root === document.body && (el.closest('form') || __cbClosest(el, CHROME))) continue;
      if (el.getAttribute('aria-disabled') === 'true' || !vis(el)) continue;
      const box = el.closest('[role=radiogroup], [role=group], [role=list], fieldset') || el.parentElement;
      if (!ariaGroups.has(box)) ariaGroups.set(box, []);
      ariaGroups.get(box).push(el);
    }
    const markIdx = o => {
      // A web component may redraw its box when clicked (Roborock's <ro-checkbox>), losing the mark: the component
      // keeps it (data-cb-hidx), so the redrawn box gets the same one back.
      const h = o.getRootNode && o.getRootNode().host;
      const single = !!(h && h.shadowRoot && h.shadowRoot.querySelectorAll('[role=radio], [role=checkbox]').length === 1);
      let i = o.getAttribute('data-cb-idx') || (single && h.getAttribute('data-cb-hidx')) || '';
      if (!i) i = prefix + (counter++);
      o.setAttribute('data-cb-idx', i);
      if (single) h.setAttribute('data-cb-hidx', i);
      return i;
    };
    for (const [box, els] of ariaGroups) {
      const item = box.closest('[role=listitem]') || box.parentElement;
      let q = '';
      const lb = box.getAttribute('aria-labelledby');
      if (lb) q = lb.split(/\s+/).map(id => txt(__cbById(box, id))).join(' ').trim();
      if (!q) q = (box.getAttribute('aria-label') || '').trim();
      if (!q && item) { const h = item.querySelector('[role=heading], legend, h1, h2, h3, h4, h5'); if (h) q = txt(h); }
      if (!q) { const prev = box.previousElementSibling; if (prev && txt(prev).length < 300) q = txt(prev); }
      const req = /\*\s*$/.test(q) || box.getAttribute('aria-required') === 'true' || !!(item && item.querySelector('[aria-label*="required" i]')) || (() => { const h = box.getRootNode && box.getRootNode().host; return !!(h && (h.hasAttribute('required') || h.getAttribute('aria-required') === 'true')); })();
      // aria-label, else the value when it says something (Google Forms), else the words shown: Roborock's tick boxes
      // carry data-value="yes" and show "I agree to the Privacy Policy and Terms and Conditions."
      const optText = o => { const a = (o.getAttribute('aria-label') || '').trim(); if (a) return a; const dv = (o.getAttribute('data-value') || '').trim(); if (dv && !/^(yes|no|true|false|on|off|y|n|1|0)$/i.test(dv)) return dv; return (txt(o) || dv).trim(); };
      const isOn = o => o.getAttribute('aria-checked') === 'true';
      if (els.length === 1 && els[0].getAttribute('role') === 'checkbox') {
        const o = els[0], ot = optText(o);
        fields.push({idx: markIdx(o), tag: 'input', type: 'checkbox', name: '', id: o.id || '',
          label: (ot + (q && !ot.includes(q) ? ' - ' + q : '')).slice(0, 300), placeholder: '', autocomplete: '',
          aria: o.getAttribute('aria-label') || '', required: req, options: [], context: q.slice(0, 300), maxlength: null,
          checked: isOn(o), linkInside: !!o.querySelector('a[href], a')});
        continue;
      }
      const g = {idx: markIdx(els[0]), tag: 'radio', type: 'radio', name: '', id: box.id || '', label: q.slice(0, 300),
        placeholder: '', autocomplete: '', aria: '', required: req, options: [], context: q.slice(0, 300), maxlength: null,
        checked: els.some(isOn)};
      for (const o of els) g.options.push({value: optText(o), text: optText(o), idx: markIdx(o)});
      fields.push(g);
    }
    // A tick box made of a hidden input, a clickable toggle and a label (PromoNow's "play and win" games: Wyke Farms,
    // Ivy's Reserve): <input type="hidden" id="terms"> <a href="#"><i class="fa fa-check"></i>Checkbox</a>
    // <label for="terms">I confirm ... and agree to the terms</label>. Ticked by clicking the toggle.
    for (const hid of __cbAll(root, 'input[type=hidden][id]')) {
      const box = hid.parentElement;
      if (!box || !/check/i.test(typeof box.className === 'string' ? box.className : '')) continue;
      const lab = box.querySelector(`label[for="${CSS.escape(hid.id)}"]`);
      const tog = Array.from(box.querySelectorAll('a, span, i, div, button')).find(t => vis(t) && !lab?.contains(t) && (t.tagName === 'A' || /check/i.test(typeof t.className === 'string' ? t.className : '')));
      if (!lab || !tog || !vis(lab) || !txt(lab)) continue;
      const field = box.closest('[class*=field], li, fieldset') || box;
      const label = txt(lab).slice(0, 300);
      const on = /^(1|true|on|yes|checked)$/i.test(hid.value || '') || /(^|\s)(checked|active|selected|ticked)(\s|$)/i.test(box.className);
      fields.push({idx: markIdx(tog), tag: 'input', type: 'checkbox', name: hid.name || '', id: hid.id, label,
        placeholder: '', autocomplete: '', aria: '', options: [], context: label, maxlength: null, checked: on,
        required: /\*\s*$/.test(label) || !!field.querySelector('.mandatory, .required, [class*=mandatory i]') || /required|mandatory/i.test(typeof field.className === 'string' ? field.className : ''),
        toggleFor: hid.id});
    }
    const btns = __cbAll(root, 'button, input[type=submit], input[type=image], input[type=button], [role=button], a.button, a.btn, a[class*=button i], a[class*=btn i], a[class*=cta i]').filter(vis);
    let formId = '';
    if (root !== document.body) {
      // Lets a paged form (Next -> Next -> Submit inside one <form>) be recognised on its later pages.
      formId = root.getAttribute('data-cb-form') || ('f' + Math.random().toString(36).slice(2, 10));
      root.setAttribute('data-cb-form', formId);
    }
    let heading = '';
    if (root !== document.body) {
      let n = root;
      outer: for (let i = 0; i < 4 && n; i++) {
        let p = n.previousElementSibling, hops = 0;
        while (p && hops < 4) {
          const h = p.matches('h1,h2,h3,h4,legend') ? p : p.querySelector('h1,h2,h3,h4');
          if (h) { heading = txt(h).slice(0, 160); break outer; }
          p = p.previousElementSibling; hops++;
        }
        n = n.parentElement;
      }
    }
    const meta = (root === document.body) ? '' : ((root.id || '') + ' ' + (typeof root.className === 'string' ? root.className : '') + ' ' + (root.getAttribute('action') || '')).toLowerCase();
    // A pop-up layer: a dialog, or anything fixed in place on top of the page (Klaviyo/Shopify sign-up pop-ups).
    let inPopup = false;
    if (root !== document.body) {
      inPopup = !!__cbClosest(root, '[role=dialog], [aria-modal=true], dialog, [class*=popup i], [class*=modal i]');
      for (let n = root; n && n !== document.body && !inPopup; n = n.parentElement) if (getComputedStyle(n).position === 'fixed') inPopup = true;
    }
    out.push({isForm: root.tagName === 'FORM', formId, fields, hasPassword: !!root.querySelector('input[type=password]'),
      submitTexts: btns.map(b => (txt(b) || b.value || b.getAttribute('aria-label') || '').slice(0, 60)),
      text: txt(root).slice(0, 1500), heading, meta, inPopup,
      inFooter: root !== document.body && !!__cbClosest(root, 'footer, [role=contentinfo], #footer, .footer, [id*=site-footer i], [class*=site-footer i], [class*=page-footer i], [id*=page-footer i]')});
  }
  return out;
}
"""

JS_MARK_SUBMIT = "(idx) => {\n" + JS_HELPERS + r"""
  const vis = __cbVis, txt = __cbTxt;
  __cbAll(document, '[data-cb-submit]').forEach(e => e.removeAttribute('data-cb-submit'));
  const el = __cbOne(`[data-cb-idx="${idx}"]`);
  // The field just filled has gone (a one-question-at-a-time form moved on by itself, Typeform): the button now on
  // screen belongs to the next question, so don't take it for this one's. compbot looks for the new question instead.
  const shown = __cbShown;
  if (el && !shown(el)) return null;
  const good = /^(enter|submit|send|sign ?up|subscribe|register|join|go|count me in|take part|enter now|enter competition|enter the (competition|draw|prize draw)|submit entry|enter draw|i'?m in|done|continue|next|confirm|win|enter to win|let'?s go|play|ok|start (the )?(game|quiz|playing|now))\b/i;
  const bad = /cancel|reset|back|close|log ?in|sign ?in|search|menu|cookie|accept all|reject|share|facebook|twitter|instagram|print|basket|cart/i;
  // Link-style buttons count too, e.g. Wayin/Cheetah forms' <a class="xCTA xButton">Submit</a> (Future plc comps), and
  // script-driven <div>s, e.g. Doctor Who Magazine's <div class="mrmButton" onclick=...>SUBMIT</div>.
  const SEL = 'button, input[type=submit], input[type=image], input[type=button], [role=button], a.button, a.btn, a[class*=button i], a[class*=btn i], a[class*=cta i], div[onclick], span[onclick], div[class*=button i], div[class*=btn i], div[class*=submit i], span[class*=button i]';
  const form = el ? (el.form || __cbClosest(el, 'form')) : null;
  // Another form's button: one whose own form has fields of its own and not ours (the footer newsletter, say).
  const otherForm = b => {
    const f = b.form || __cbClosest(b, 'form');
    if (!f || !el || f === form || __cbContains(f, el)) return false;
    return Array.from(f.querySelectorAll('input:not([type=hidden]), textarea, select')).some(vis);
  };
  const after = b => !!(el && (el.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING));
  const score = b => {
    if (!vis(b) || otherForm(b)) return -99;
    const t = (txt(b) || b.value || b.getAttribute('aria-label') || '').trim();
    const plain = b.tagName === 'DIV' || b.tagName === 'SPAN';
    if (plain && (t.length > 30 || b.querySelector('input, select, textarea, button, a'))) return -99;
    const type = (b.getAttribute('type') || '').toLowerCase();
    let s = 0;
    // A <button> with no type inside a form submits it.
    if (type === 'submit' || (b.tagName === 'INPUT' && type !== 'button') || (b.tagName === 'BUTTON' && !type && b.closest('form'))) s += 3;
    else if (b.tagName === 'INPUT') s += 1;  // <input type="button" value="Next">, e.g. Dotdigital's paged forms
    if (good.test(t)) s += 4;
    if (bad.test(t)) s -= 6;
    if (b.tagName === 'A' || plain) s -= 1;
    if (after(b)) s += 1;  // a form's button comes after its fields
    return s;
  };
  // The field's own form first, then wider and wider boxes around it until a likely submit button turns up (Great
  // British Chefs has no <form>; Riddle puts "Submit and continue" in a <form> of its own). The walk starts from the
  // form, not the field: a page builder (Leadfamly, JYSK's game) puts its "Start game" button in a block of its own
  // beside the form's, a dozen boxes up from the form and more from the field. A field drawn inside a web component
  // (Roborock's email box) climbs out of its shadow root to the form around it.
  const up = n => n.parentElement || (n.getRootNode && n.getRootNode().host) || null;
  const roots = [];
  if (form) roots.push(form);
  const from = form || el;
  for (let n = from && up(from), i = 0; n && i < 12; n = up(n), i++) if (!roots.includes(n)) roots.push(n);
  if (!roots.length) roots.push(document.body);
  let best = null, bestScore = -99;
  for (const root of roots) {
    let rb = null, rs = -99;
    for (const b of __cbAll(root, SEL)) { const s = score(b); if (s > rs) { rb = b; rs = s; } }
    if (rb && (rs >= 5 || (root === form && rs >= 0))) { best = rb; bestScore = rs; break; }
    if (rs > bestScore) { best = rb; bestScore = rs; }
  }
  if (!best || bestScore < (best && form && __cbContains(form, best) ? 0 : 2)) {
    // A spin-to-win wheel is the entry's own button: Free Spin Daily's form has no submit button, you click its wheel
    // (an <svg>) once your email is in. Only a big drawing that's meant to be clicked (it shows a hand pointer), inside
    // the entry form or in a box that says it's a wheel.
    const big = w => { const r = w.getBoundingClientRect(); return vis(w) && r.width >= 120 && r.height >= 120; };
    const wheelish = w => !!__cbClosest(w, '[id*=wheel i], [class*=wheel i], [id*=spin i], [class*=spin i]');
    const pointer = w => [w].concat(Array.from(w.querySelectorAll('*')).slice(0, 400)).some(e => getComputedStyle(e).cursor === 'pointer');
    const pool = form ? __cbAll(form, 'svg, canvas') : roots.slice(0, 6).flatMap(r => __cbAll(r, 'svg, canvas'));
    const wheel = pool.find(w => big(w) && !(w.parentElement && w.parentElement.closest('svg')) && pointer(w) && (form || wheelish(w)));
    if (!wheel) return null;
    wheel.setAttribute('data-cb-submit', '1');
    return 'the prize wheel';
  }
  // A styled box drawn under a see-through real button (Parkdean's Sitecore form: <input type="submit" value="Send">
  // at opacity 0 over <div class="form__btn-view">Send</div>): press the real button, or nothing gets sent.
  if (best.tagName === 'DIV' || best.tagName === 'SPAN') {
    const bt = (txt(best) || '').toLowerCase();
    const twin = Array.from((best.parentElement || best).querySelectorAll('input[type=submit], input[type=image], button'))
      .find(c => c !== best && !best.contains(c) && getComputedStyle(c).display !== 'none' &&
        ((c.tagName === 'INPUT' ? c.value : txt(c)) || '').trim().toLowerCase() === bt);
    if (twin) best = twin;
  }
  best.setAttribute('data-cb-submit', '1');
  return (txt(best) || best.value || 'submit').slice(0, 60);
}
"""

JS_SET_CHECKED = "([idx, want]) => {\n" + JS_HELPERS + r"""
  let el = __cbOne(`[data-cb-idx="${idx}"]`);
  if (!el) {
    // Redrawn after a click (Roborock's tick boxes): find the box again through the web component holding it.
    const h = __cbOne(`[data-cb-hidx="${idx}"]`);
    el = h && h.shadowRoot && h.shadowRoot.querySelector('[role=checkbox], [role=radio]');
    if (el) el.setAttribute('data-cb-idx', idx);
  }
  if (!el) return false;
  if (el.tagName !== 'INPUT' && el.hasAttribute('role')) {  // ARIA tick box / radio (Google Forms): click until it agrees
    // Read it afresh each time: a web component may redraw the box when it's clicked.
    const cur = () => { const h = __cbOne(`[data-cb-hidx="${idx}"]`); return (h && h.shadowRoot && h.shadowRoot.querySelector('[role=checkbox], [role=radio]')) || el; };
    if ((cur().getAttribute('aria-checked') === 'true') !== want) cur().click();
    const now = cur();
    now.setAttribute('data-cb-idx', idx);
    return (now.getAttribute('aria-checked') === 'true') === want;
  }
  if (el.checked !== want) { const l = el.labels && el.labels[0]; (l || el).click(); }
  if (el.checked !== want && el.type === 'checkbox') { el.click(); }
  if (el.checked !== want) {
    el.checked = want;
    el.dispatchEvent(new Event('input', {bubbles: true}));
    el.dispatchEvent(new Event('change', {bubbles: true}));
  }
  return el.checked === want;
}
"""

JS_VALIDITY = "(idx) => {\n" + JS_HELPERS + r"""
  const el = __cbOne(`[data-cb-idx="${idx}"]`);
  const form = el && el.form;
  if (!form || form.noValidate) return [];  // the site validates itself
  // Only what's on screen: a paged form keeps its later pages' required fields in the same <form>, hidden.
  const shown = e => __cbVis(e) || (e.labels && Array.from(e.labels).some(__cbVis)) || __cbVis(e.parentElement);
  return Array.from(form.elements).filter(e => e.willValidate && !e.checkValidity() && shown(e))
    .filter(e => !(e.validity.patternMismatch && e.getAttribute('pattern') === '' && !e.validity.valueMissing))
    .map(e => ((e.labels && e.labels[0] ? e.labels[0].innerText : '') || e.name || e.id || e.type).trim().slice(0, 80));
}
"""

JS_COOKIES = "(acceptMode) => {\n" + JS_HELPERS + r"""
  const vis = __cbVis;
  // Normally compbot refuses cookies. acceptMode is the second try on a page that showed no entry form after a refusal
  // (some sites only load their competition embed once you accept).
  const rejectIds = ['onetrust-reject-all-handler', 'CybotCookiebotDialogBodyButtonDecline', 'didomi-notice-disagree-button',
    'truste-consent-required', 'cookie-reject', 'ccc-reject-settings'];
  const acceptIds = ['onetrust-accept-btn-handler', 'CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll',
    'CybotCookiebotDialogBodyButtonAccept', 'didomi-notice-agree-button', 'truste-consent-button', 'cookie-accept',
    'ccc-recommended-settings'];
  const mark = b => { __cbAll(document, '[data-cb-cookie]').forEach(e => e.removeAttribute('data-cb-cookie')); b.setAttribute('data-cb-cookie', '1'); };
  for (const id of (acceptMode ? acceptIds : rejectIds.concat(acceptIds))) { const b = document.getElementById(id); if (b && vis(b)) { mark(b); return id; } }
  const reject = /^(reject all|reject|reject all cookies|decline|decline all|necessary only|only necessary|essential only|use necessary cookies only|refuse all|deny|deny all|disagree|do not consent|i do not accept( cookies)?|i don'?t accept( cookies)?|continue without accepting|continue without agreeing|(reject|decline) (all )?(and|&) close|reject non-?essentials?( cookies)?|reject (optional|additional|non-?necessary) cookies|(accept|allow|use) (only )?(essential|necessary|required) cookies( only)?|(accept|allow) (only )?(essential|necessary)( only)?|only (essential|necessary|required) cookies)$/i;
  const accept = /^(accept all|accept|accept all cookies|accept cookies|i accept|i accept( all)? cookies|agree|i agree|allow all|allow all cookies|allow cookies|got it|ok|okay|agree and close|agree & close|accept & close|accept and close|accept all (and|&) close|yes,? i'?m happy|i understand|understood|ok,? got it|that'?s fine|accept (and|&) continue|accept all (and|&) continue|agree (and|&) continue|consent)$/i;
  // Consent managers' own boxes too: Shopify's banner is a role=alertdialog, Usercentrics draws its banner in a shadow
  // root under #usercentrics-root, CookieYes uses cky-*, Termly / iubenda / Osano / Klaro their own names.
  const banner = '[id*=cookie i],[class*=cookie i],[id*=consent i],[class*=consent i],[id*=gdpr i],[class*=gdpr i],[class*=cmp i],[id*=cmp i],[aria-label*=cookie i],[aria-label*=consent i],[id*=privacy i],[class*=privacy i],[role=dialog],[role=alertdialog],[aria-modal=true],[id*=shopify-pc i],[id*=usercentrics i],[data-testid^=uc-],[class*=cky-],[class*=termly i],[id*=termly i],[class*=iubenda i],[id*=iubenda i],[class*=osano i],[class*=klaro i]';
  // Only a consent-manager *iframe* counts as "all of this frame is the banner" - never the competition page itself.
  const framey = window !== window.top && /sp_message|consent|cookie|privacy-mgmt|cmp/i.test(location.href);
  // Never press a button belonging to a real form (one with text/email fields): that could submit an entry.
  const inEntryForm = b => { const f = b.closest('form'); return !!(f && f.querySelector('input[type=text],input[type=email],input:not([type]),textarea')); };
  // Nor an embed's own "Want to see this content? [Accept and continue]" placeholder (reveal_consented_embed's job):
  // pressed while the site's consent dialog is still open, it loses the consent and Gardener's World's Riddle entry
  // form never loads.
  const embedPh = /want to see this content|this content is (blocked|hidden|not available)|to (view|see|load|display) this content/i;
  const inEmbedPlaceholder = b => {
    if (framey) return false;
    if (b.closest('[class*=placeholder i]')) return true;
    for (let n = b.parentElement, i = 0; n && i < 4; n = n.parentElement, i++) { const t = __cbTxt(n); if (t.length < 700 && embedPh.test(t)) return true; }
    return false;
  };
  // A consent dialog's tabs ("Consent / Details / About" in Cookiebot's) only switch what it shows.
  const btns = __cbAll(document, 'button, [role=button], a, input[type=button]').filter(b => vis(b) && !inEntryForm(b) && !inEmbedPlaceholder(b) && b.getAttribute('role') !== 'tab' && !b.closest('[role=tablist]'));
  for (const re of (acceptMode ? [accept] : [reject, accept])) {
    for (const b of btns) {
      const t = (b.innerText || b.value || b.textContent || '').replace(/\s+/g, ' ').trim();
      if (re.test(t) && (framey || __cbClosest(b, banner))) { mark(b); return t; }
    }
  }
  return null;
}
"""

# "Are you over 18?" pop-ups (drinks brands) that sit on top of the page and its entry form.
JS_AGE_GATE = "() => {\n" + JS_HELPERS + r"""
  const vis = __cbVis, txt = __cbTxt;
  const ask = /\b(are you (over|aged?) (18|eighteen)|over (18|eighteen)\s*\?|of legal (drinking|purchase|purchasing) age|verify (your|that you are of legal) age|confirm (that )?you are (over|at least|aged?) (18|eighteen)|age verification)\b/i;
  const yes = /^(yes|yes,? i am|yes,? i'?m over (18|eighteen)|i am( over)? (18|eighteen)( or over)?|i'?m over (18|eighteen)|over (18|eighteen)|i am of legal (drinking )?age|enter|enter site|enter the site|confirm|i confirm)!?$/i;
  // (Brains Brewery's Blockify gate is a fixed #av-overlay-wrap inside a box that has no size of its own.)
  for (const box of document.querySelectorAll('[role=dialog], [aria-modal=true], dialog, [class*=age i], [id*=age i], [class*=modal i], [class*=popup i], [class*=overlay i], [id*=overlay i], [class*=verif i], [id*=verif i]')) {
    if (!vis(box)) continue;
    const t = txt(box);
    if (t.length > 900 || !ask.test(t)) continue;
    // An entry form that asks "Are you over 18?" as one of its questions isn't an age gate: its "Enter" button
    // would send the entry (in a dry run too). Only a box with nothing to fill in counts.
    if (Array.from(box.querySelectorAll('input:not([type=hidden]):not([type=checkbox]):not([type=radio]), textarea, select')).some(vis)) continue;
    const inEntryForm = b => { const f = b.closest('form'); return !!(f && Array.from(f.querySelectorAll('input:not([type=hidden]), textarea, select')).some(vis)); };
    const b = Array.from(box.querySelectorAll('button, a, [role=button], input[type=button]')).find(x =>
      vis(x) && (x.getAttribute('type') || '').toLowerCase() !== 'submit' && !inEntryForm(x) && yes.test(txt(x) || x.value || ''));
    if (b) { document.querySelectorAll('[data-cb-cookie]').forEach(e => e.removeAttribute('data-cb-cookie')); b.setAttribute('data-cb-cookie', '1'); return txt(b) || b.value; }
  }
  return null;
}
"""

JS_CAPTCHA = "() => {\n" + JS_HELPERS + r"""
  // Only *interactive* challenges count. Invisible reCAPTCHA/hCaptcha just score the visit in the background (the
  // site decides); if they escalate to a real challenge that shows up here and compbot stops.
  const shown = el => {
    const r = el.getBoundingClientRect(), st = getComputedStyle(el);
    if (r.width < 30 || r.height < 30 || st.visibility === 'hidden' || st.display === 'none' || parseFloat(st.opacity || '1') < 0.1) return false;
    if (r.bottom < 0 || r.right < 0) return false;
    for (let p = el.parentElement; p; p = p.parentElement) {
      const ps = getComputedStyle(p);
      if (ps.visibility === 'hidden' || ps.display === 'none' || parseFloat(ps.opacity || '1') < 0.1) return false;
    }
    return true;
  };
  for (const f of __cbAll(document, 'iframe')) {
    const s = f.src || '';
    if (/recaptcha\/(api2|enterprise)\/anchor/.test(s) && !/size=invisible/.test(s) && shown(f)) return 'reCAPTCHA checkbox';
    if (/recaptcha\/(api2|enterprise)\/bframe/.test(s) && shown(f)) return 'reCAPTCHA challenge';
    if (/hcaptcha\.com/.test(s) && !/invisible/.test(s) && shown(f)) return 'hCaptcha';
    if (/challenges\.cloudflare\.com/.test(s) && shown(f)) return 'Cloudflare Turnstile';
    if (/captcha/i.test(f.title || '') && !/invisible|recaptcha|hcaptcha/i.test(s + ' ' + f.title) && shown(f)) return 'CAPTCHA';
  }
  for (const sel of ['.h-captcha:not([data-size="invisible"])', '.cf-turnstile', '#px-captcha', '.frc-captcha',
                     'input[name*="captcha" i]:not([type=hidden])', '#captcha', '.captcha']) {
    for (const el of __cbAll(document, sel)) if (shown(el)) return sel;
  }
  // A bot-check page replaces the whole site, so only the main page counts, and only when it shows no form. Adverts
  // and widgets in their own small frames sometimes say "access denied" / "403 forbidden" (seen on Rayo's pages,
  // which then got wrongly treated as blocking compbot).
  if (window !== window.top) return null;
  const formInputs = __cbAll(document, 'input[type=text], input[type=email], input[type=tel], input:not([type]), textarea').filter(__cbVis);
  if (formInputs.length >= 2) return null;
  const head = (document.title + ' ' + (document.body ? document.body.innerText.slice(0, 600) : '')).toLowerCase();
  // AWS WAF's puzzle page (AEG Presents): "Human Verification - Let's confirm you are human ... Begin".
  if (/just a moment|verify you are human|human verification|confirm (that )?you('| a)re (a )?human|checking your browser|are you a robot|attention required|access denied|request blocked|unusual traffic|verification failed|403 forbidden|pardon our interruption/.test(head)) return 'challenge-page';
  if (__cbAll(document, '.amzn-captcha-verify-button, #captcha-container [class*=amzn-captcha]').some(__cbVis)) return 'challenge-page';
  return null;
}
"""

JS_TERMS_LINKS = r"""
() => Array.from(document.querySelectorAll('a[href]'))
  .filter(a => /terms|t\s*&\s*c|t&cs|rules|conditions/i.test((a.innerText || '') + ' ' + a.getAttribute('href')))
  .map(a => a.href).filter(h => /^https?:/i.test(h)).slice(0, 3)
"""

JS_REVEAL = "([dryRun, linksOnly]) => {\n" + JS_HELPERS + r"""
  const vis = __cbVis;
  // Emoji, and a footnote mark on the end ("enter to win¹", Dacia), aren't part of what the button says.
  const txt = el => __cbTxt(el).replace(/[\u{1F000}-\u{1FAFF}\u{2600}-\u{27BF}\u{2B00}-\u{2BFF}\u{FE0F}\u{200D}]/gu, '').replace(/\s+/g, ' ').trim().replace(/\s*[\u00B9\u00B2\u00B3\u2070-\u2079*\u2020\u2021]+$/u, '');
  // Buttons that only open the entry form or quiz: safe to press even in a dry run.
  const safe = /^((let'?s )?(start|begin|take|do|play|try)( the| our| this| a)?( quiz| game| competition| challenge| test)?( now| here)?|get started|let'?s (go|start|play)|show (the )?(form|questions?)|reveal (the )?(form|question)|continue)!?$/i;
  // Buttons that might themselves submit an entry: only pressed for real entries.
  const enter = /^(enter( now| here| (the |this |our )?(competition|comp|contest|giveaway|prize draw|draw|quiz|reader treat)( here| now)?| to win|( now)? for free)?|(click|tap) (here )?to (enter|win)( the (competition|comp|contest|giveaway|prize draw|draw))?( now| here)?|click here to enter now|take part|enter (&|and) win|i want to win|join (in|now|today)|join (the |this |our )?(contest|competition|comp|giveaway|prize draw|draw)|(join|sign ?up|subscribe|register|opt in)( now)? to enter|count me in|(submit|send) your entry)!?$/i;
  // "For your chance to win, click HERE and complete the online form": the word "here" is the link to the entry form.
  const hereWord = /^(click )?here!?$/i;
  const hereSentence = /\b(enter|entry|entries|form|chance to win|to win)\b/i;
  const notEntry = /\b(terms|t ?& ?c'?s?|t'?s ?(&|and) ?c'?s|conditions|rules|privacy|cookies?|unsubscribe|newsletter|subscribe|winners?|results?|previous|book now|tickets? (from|at)|order)\b/i;
  const notEntryPath = /\/(terms|t-?and-?c|tandc|privacy|cookie|rules|winners?)\b/i;
  // A start button greyed out until "I've read the rules" is ticked: that box is the gate.
  const gateRe = /\b(read|understood?|accept|agree|ready|rules|terms|t'?s? ?(&|and) ?c'?s|conditions|over (the age of )?18|18 or over|aged 18)\b/i;
  const notGate = /marketing|newsletter|offers|partners|third|e-?mail me|contact me|keep me (updated|informed)|updates|news\b/i;
  const isDisabled = b => b.disabled || b.getAttribute('aria-disabled') === 'true' || /(^|\s)(is-)?disabled(\s|$)/.test(typeof b.className === 'string' ? b.className : '');
  const findGate = b => {
    let n = b.parentElement;
    for (let i = 0; i < 5 && n; i++, n = (n === document.body ? null : n.parentElement)) {
      for (const c of n.querySelectorAll('input[type=checkbox]')) {
        if (c.checked || c.disabled) continue;
        const lab = (c.labels && c.labels[0]) || c.closest('label');
        if (!(vis(c) || (lab && vis(lab)))) continue;
        const t = txt(lab) || txt(c.parentElement);
        if (gateRe.test(t) && !notGate.test(t)) return c;
      }
    }
    return null;
  };
  const h1 = document.querySelector('h1');
  const top0 = h1 ? h1.getBoundingClientRect().top + scrollY : 0;
  // A list of the site's other competitions isn't this one's entry (Global's WIN: "Other ways to WIN!" with an ENTER
  // link under each): pressing one opens a different competition. Only where the two paths part ways is compared, so
  // a shared locale or category (/en-gb/, /cars/) doesn't make them one competition. A link whose own part shares this
  // competition's id or name (/competition/123/win-a-car -> /competition/123/enter, /win-a-car -> /win-a-car-entry) or
  // names nothing in particular (/competitions/entry-form) is this competition's.
  const SECTION = /^(competitions?|comps?|giveaways?|prize-?draws?|contests?|sweepstakes)$/i;
  const GENERIC_WORD = /^(a|the|to|how|here|now|online|page|enter|entry|entries|form|apply|join|register|sign|up|signup|submit|participate|play|start|win|details|index|competitions?|comps?|giveaways?|prize|draws?|contests?)$/i;
  const compPath = p => /\/(competitions?|comps?|giveaways?|prize-?draws?|contests?|sweepstakes)\/[^/]+/i.test(p);
  const trimPath = p => p.replace(/\/+$/, '');
  const segs = p => p.split('/').filter(Boolean).map(s => { try { return decodeURIComponent(s).toLowerCase(); } catch (e) { return s.toLowerCase(); } }).map(s => s.replace(/\.[a-z0-9]{2,5}$/, '')).filter(s => s && !SECTION.test(s));
  const generic = s => s.split(/[-_]+/).filter(Boolean).every(w => GENERIC_WORD.test(w));
  const isId = s => /^\d{3,}$/.test(s);
  // One name extends the other only by generic words: win-a-car -> win-a-car-entry (not win-a-car-and-caravan).
  const extendsName = (x, y) => y.length >= 5 && x.startsWith(y) && generic(x.slice(y.length));
  const related = (x, y) => x === y || extendsName(x, y) || extendsName(y, x);
  const here = trimPath(location.pathname);
  const hereSegs = segs(here);
  const toOtherComp = b => {
    if (b.tagName !== 'A' || !compPath(here)) return false;
    let u;
    try { u = new URL(b.href, location.href); } catch (e) { return false; }
    const p = trimPath(u.pathname);
    if (u.host !== location.host || !compPath(p) || p === here || p.startsWith(here + '/')) return false;
    const own = segs(p);
    let k = 0;
    while (k < own.length && k < hereSegs.length && own[k] === hereSegs[k]) k++;
    const mine = hereSegs.slice(k), theirs = own.slice(k);
    if (!theirs.length) return false;
    const myIds = mine.filter(isId), theirIds = theirs.filter(isId);
    if (myIds.length && theirIds.length) return !theirIds.some(i => myIds.includes(i));  // two different ids
    if (theirs.some(s => mine.some(m => related(s, m)))) return false;
    // A page known only by its name, linking to a numbered entry step (/competitions/enter/48213), is still this one.
    if (!myIds.length && theirs.some(generic) && theirs.every(s => generic(s) || isId(s))) return false;
    return theirs.some(s => !generic(s) && (/\d{3,}/.test(s) || s.includes('-')));
  };
  let best = null, bestScore = -1e9, bestGate = null, bestLabel = '';
  // A <button> is a submit button unless it says otherwise; links and type=button ones can't send a form.
  const couldSubmit = b => b.tagName === 'BUTTON' ? (b.getAttribute('type') || 'submit').toLowerCase() === 'submit'
    : b.tagName === 'INPUT' ? /^(submit|image)$/i.test(b.type || '') : false;
  // A form with nothing to fill in can't send your details: its button only starts the competition (Qualifio's
  // <form id="launchGame"> with just a "Click here" button, Chicago Town and Currys).
  const fillable = 'input:not([type=hidden]):not([type=submit]):not([type=button]):not([type=image]):not([type=reset]), select, textarea';
  const starter = /^(click here|participate|participate now|take part|start|start now|play|play now|play the game|enter|enter now|begin|let'?s go|go|continue|next|i'?m in)!?$/i;
  const opensForm = (b, t) => { const f = b.form || b.closest('form'); return !!(f && starter.test(t) && !Array.from(f.querySelectorAll(fillable)).some(e => vis(e) || (e.labels && Array.from(e.labels).some(vis)))); };
  for (const b of __cbAll(document, 'button, a, [role=button], input[type=button], input[type=submit]')) {
    if (!vis(b) || b.hasAttribute('data-cb-tried') || toOtherComp(b)) continue;
    let t = (txt(b) || b.value || '').trim();
    // A button carrying its own small print ("ENTER FOR FREE / By clicking enter for free, you agree to the Terms and
    // Conditions", Make Me A Winner) says what its first line says.
    const lines = String(b.innerText || '').split('\n').map(s => s.replace(/\s*[\u00B9\u00B2\u00B3\u2070-\u2079*\u2020\u2021]+$/u, '').trim()).filter(Boolean);
    if (lines.length > 1 && lines[0].length <= 40 && !safe.test(t) && !enter.test(t) && (safe.test(lines[0]) || enter.test(lines[0]))) t = lines[0];
    const opener = opensForm(b, t);
    // Never press anything that could submit a form. Inside a form, only a quiz or form opener that can't send it
    // (fishdeal's quiz is one big <form> opened by a "Take the Quiz" link), or the button of a form with no fields.
    if ((b.getAttribute('type') || '').toLowerCase() === 'submit' && !opener) continue;
    if (b.closest('form') && !opener && !(safe.test(t) && !couldSubmit(b))) continue;
    const isLink = b.tagName === 'A' && /^https?:/i.test(b.href || '');
    const offsite = isLink && new URL(b.href, location.href).host !== location.host;
    const samePage = isLink && new URL(b.href, location.href).href.split('#')[0] === location.href.split('#')[0];
    let isSafe = safe.test(t) || opener, isEnter = enter.test(t), isHere = false;
    if (!isSafe && !isEnter && isLink && !samePage && hereWord.test(t)) {
      const box = b.closest('p, li, td, h2, h3, h4, h5, div') || b.parentElement;
      const whole = box ? txt(box) : '';
      const sentence = whole.split(/(?<=[.!?])\s+/).find(s => s.includes(t)) || whole;
      let path = '';
      try { path = new URL(b.href, location.href).pathname; } catch (e) {}
      isHere = sentence.length <= 320 && hereSentence.test(sentence) && !notEntry.test(sentence) && !notEntryPath.test(path);
    }
    if (!isSafe && !isEnter && !isHere) continue;
    // Links-only: when the page's only form is a newsletter sign-up, look for a link to the real entry form elsewhere.
    if (linksOnly && (!isLink || samePage || isSafe && !isEnter)) continue;
    if (isEnter && !isSafe && dryRun && !isLink) continue;
    let gate = null;
    if (isDisabled(b)) { gate = findGate(b); if (!gate) continue; }
    let s = 0;
    if (/quiz|competition|draw|giveaway|enter/i.test(t)) s += 6;
    if (isHere) s += 4;
    if (/^(play|play now|start|begin|try)!?$/i.test(t)) s -= 4;          // generic: could be a game or video
    if (/^continue$/i.test(t)) s -= 3;                                    // e.g. a form's welcome screen
    if (offsite && /^(play|start|begin|try|take)/i.test(t)) s -= 8;       // e.g. a fantasy-game promo
    if (__cbClosest(b, 'main, article, [role=main]')) s += 2;
    if (__cbClosest(b, 'header, nav, footer, aside, [role=navigation], [role=banner], [role=contentinfo]')) s -= 8;
    s -= Math.min(6, Math.abs(b.getBoundingClientRect().top + scrollY - top0) / 600);  // nearer the headline
    if (s > bestScore) { best = b; bestScore = s; bestGate = gate; bestLabel = t; }
  }
  if (!best || bestScore < -6) return null;
  __cbAll(document, '[data-cb-reveal],[data-cb-gate]').forEach(e => { e.removeAttribute('data-cb-reveal'); e.removeAttribute('data-cb-gate'); });
  best.setAttribute('data-cb-reveal', '1');
  best.setAttribute('data-cb-tried', '1');  // if it doesn't lead anywhere, the next-best button gets a turn
  let gateLabel = null;
  if (bestGate) {
    bestGate.setAttribute('data-cb-gate', '1');
    const lab = (bestGate.labels && bestGate.labels[0]) || bestGate.closest('label');
    gateLabel = (txt(lab) || txt(bestGate.parentElement)).slice(0, 120);
  }
  return {label: bestLabel, gate: gateLabel, href: best.tagName === 'A' ? (best.href || '') : ''};
}
"""

# Click-to-answer quizzes: a question (text with "?") followed by a set of answer buttons/tiles that aren't form
# fields. Marks each group's options [data-cb-opt=gNoM] and the best "next/reveal/see results" button [data-cb-next].
JS_QUIZ_SCAN = "([skip, focus, dryRun]) => {\n" + JS_HELPERS + r"""
  const vis = __cbVis;
  const clean = s => (s || '').replace(/[\u{1F000}-\u{1FAFF}\u{2600}-\u{27BF}\u{2B00}-\u{2BFF}\u{FE0F}\u{200D}\u{20E3}]/gu, ' ').replace(/\s+/g, ' ').trim();
  const txt = el => clean(el ? (el.innerText || el.textContent || '') : '');
  const cls = el => String((el && (typeof el.className === 'string' ? el.className : (el.getAttribute && el.getAttribute('class')))) || '');
  const tok = (el, words) => new RegExp('(^|[\\s_-])(' + words + ')([\\s_-]|$)', 'i').test(cls(el));
  const OFF = 'header, nav, footer, aside, [role=navigation], [role=banner], [role=contentinfo]';
  const DIALOG = '[role=dialog], [aria-modal=true], dialog, [class*=modal i]';
  const CLICKY = 'button, [role=button], [role=radio], [role=option], [role=checkbox], [role=menuitemradio], label, a';
  const CONSENT = /cookie|consent|gdpr|onetrust|didomi|cookiebot|sp_message|privacy-?(mgmt|manager|center|centre)/i;
  const NOT_QUIZ = /\b(was (this|it) (page |article |answer )?(helpful|useful)|feedback|rate (this|our|us)|how did we do|recommend us|cookies?|newsletter|log ?in|sign ?in|search|forgot (your )?password|click here|tap here|before anyone else|google (feed|news|discover)|follow us|sign ?up|subscribe|don'?t miss)\b/i;
  const BAD_OPT = /^(share|tweet|facebook|twitter|instagram|whatsapp|e-?mail|copy link|print|close|cancel|back|menu|search|log ?in|sign ?in|accept( all)?|reject( all)?|cookie settings|read more)$/i;
  // Teaser cards for other articles or competitions ("515 - Win! Prize Crossword. Enter now for your chance..."),
  // not answers (seen on Yours magazine after submitting an entry).
  const TEASER = /\b(enter now|read more|find out more|learn more|see more|shop now|buy now|for your chance to win|chance to win)\b/i;
  const WRONG = 'incorrect|wrong|is-wrong|false|error|fail|failed|invalid';
  const RIGHT = 'correct|is-correct|right|success|true|valid';
  const SEL = 'selected|chosen|picked|checked|is-selected|is-active|active';
  const LOCK = 'locked|disabled|answered|complete|completed|done|is-locked|is-disabled|is-answered';
  const entryForm = el => { const f = el.closest('form'); return !!(f && Array.from(f.querySelectorAll('input[type=text], input[type=email], input[type=tel], input:not([type]), textarea')).some(vis)); };
  const isDis = el => !!(el.disabled || el.getAttribute('aria-disabled') === 'true' || tok(el, 'disabled|locked|is-disabled|is-locked') || el.closest('fieldset[disabled]'));
  // Is this the element a person would actually click at its centre? (false = something covers or clips it;
  // null = it's off-screen, so we can't tell)
  const hits = el => {
    const r = el.getBoundingClientRect();
    const x = r.left + r.width / 2, y = r.top + Math.min(r.height / 2, 20);
    if (x < 0 || y < 0 || x >= innerWidth || y >= innerHeight) return null;
    const h = document.elementFromPoint(x, y);
    return !!h && (el === h || el.contains(h));
  };
  // Pop-ups that are open now (e.g. the quiz itself, or its "correct! / next question" layer).
  const openDialogs = Array.from(document.querySelectorAll(DIALOG)).filter(d => {
    if (!vis(d)) return false;
    const st = getComputedStyle(d), r = d.getBoundingClientRect();
    return (st.position === 'fixed' || st.position === 'absolute') && r.width * r.height > 0.2 * innerWidth * innerHeight;
  });
  const reachable = el => { const h = hits(el); return h === true || (h === null && (!openDialogs.length || openDialogs.some(d => d.contains(el)))); };
  document.querySelectorAll('[data-cb-opt],[data-cb-next],[data-cb-retry]').forEach(e => { e.removeAttribute('data-cb-opt'); e.removeAttribute('data-cb-next'); e.removeAttribute('data-cb-retry'); });
  if (!document.body) return {groups: [], next: null, retry: null, quizNext: false};

  // Question elements: the block holding a "?" (innermost, so not the whole card).
  const qList = [];
  const seen = new Set();
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT,
    {acceptNode: n => n.nodeValue.indexOf('?') >= 0 ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_REJECT});
  let tn;
  while ((tn = walker.nextNode()) && qList.length < 300) {
    let el = tn.parentElement;
    while (el && /^(SPAN|B|STRONG|EM|I|U|SMALL|MARK|FONT|SUP|SUB)$/.test(el.tagName) && el.parentElement && txt(el.parentElement).length <= 300) el = el.parentElement;
    if (!el || seen.has(el) || /^(SCRIPT|STYLE|NOSCRIPT|TEMPLATE|TEXTAREA|OPTION|TITLE)$/.test(el.tagName)) continue;
    seen.add(el);
    if (el.closest(CLICKY) || el.closest(OFF)) continue;
    const t = txt(el);
    if (t.length < 8 || t.length > 300 || t.indexOf('?') < 0 || NOT_QUIZ.test(t) || !vis(el)) continue;
    let bad = false;
    for (let a = el, k = 0; a && k < 10; a = a.parentElement, k++) if (CONSENT.test((a.id || '') + ' ' + cls(a))) { bad = true; break; }
    if (!bad && !entryForm(el)) qList.push(el);
  }

  const explicit = el => el.matches('button, [role=button], [role=radio], [role=option], [role=checkbox], [role=menuitemradio], label, [onclick]') || el.tagName.indexOf('-') > 0 || !!el.querySelector('input[type=radio], input[type=checkbox]');
  const optionLike = el => {
    if (el.matches('input, select, textarea, option, img, svg, path, br, hr, iframe, script, style, source, picture')) return false;
    if (el.querySelector('input:not([type=radio]):not([type=checkbox]):not([type=hidden]), select, textarea')) return false;
    const t = txt(el);
    if (!t || t.length > 160 || BAD_OPT.test(t) || TEASER.test(t) || /\?$/.test(t)) return false;
    if (el.hasAttribute('aria-expanded') || el.hasAttribute('aria-haspopup')) return false;  // accordions, menus
    if (el.tagName === 'A') { const h = el.getAttribute('href') || ''; if (h && !/^(#|javascript:)/i.test(h)) return false; }
    if (!vis(el)) return false;
    if (explicit(el) || el.matches('[tabindex]:not([tabindex="-1"])')) return true;
    return getComputedStyle(el).cursor === 'pointer';
  };
  const follows = (a, b) => !!(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
  const findGroup = (q, nextQ) => {
    let a = q.parentElement;
    for (let lvl = 0; lvl < 5 && a && a !== document.documentElement; lvl++, a = a.parentElement) {
      const els = a.querySelectorAll('*');
      if (els.length > 2500) break;
      const byParent = new Map();
      for (const e of els) {
        if (!follows(q, e) || q.contains(e) || e.contains(q)) continue;
        if (nextQ && !follows(e, nextQ)) continue;
        const p = e.parentElement;
        if (!p || p.closest(CLICKY)) continue;  // e.g. the letter + text inside one answer button
        if (!optionLike(e)) continue;
        if (!byParent.has(p)) byParent.set(p, []);
        byParent.get(p).push(e);
      }
      let pick = null;
      for (const [p, kids] of byParent) {
        const tag = kids[0].tagName;
        const same = kids.filter(k => k.tagName === tag);
        if (same.length < 2 || same.length > 10) continue;
        const ex = same.every(explicit);
        if (!pick || (ex && !pick.ex)) pick = {parent: p, opts: same, ex};
        if (pick.ex) break;
      }
      if (pick) return pick;
    }
    return null;
  };
  const optText = o => {
    const kids = Array.from(o.children).filter(c => txt(c));
    if (kids.length >= 2 && /^[A-Ha-h1-9][\).:]?$/.test(txt(kids[0]))) { const rest = clean(kids.slice(1).map(txt).join(' ')); if (rest) return rest.slice(0, 160); }
    const t = txt(o), m = t.match(/^([A-Ha-h])[\).:\-]\s+(\S.*)$/);
    return (m ? m[2] : t).slice(0, 160);
  };

  const groups = [];
  let focusEl = null, scrolled = false;
  for (let i = 0; i < qList.length && groups.length < 6; i++) {
    const q = qList[i], question = txt(q);
    if (focus && question === focus) focusEl = q;
    if ((skip || []).includes(question)) continue;
    const g = findGroup(q, qList[i + 1]);
    if (!g) continue;
    let locked = g.opts.every(isDis);
    for (let a = g.parent, k = 0; a && k < 3 && !locked; a = a.parentElement, k++) if (tok(a, LOCK)) locked = true;
    if (!locked && !scrolled) {
      // Bring the question into view by scrolling the window only (scrolling the quiz's own box would shift a
      // carousel to a slide it isn't on), so we can check nothing covers the answers.
      scrolled = true;
      const r = q.getBoundingClientRect(), last = g.opts[g.opts.length - 1].getBoundingClientRect();
      if (r.top < 0 || last.bottom > innerHeight) window.scrollBy(0, r.top - Math.max(40, (innerHeight - (last.bottom - r.top)) / 2));
    }
    const area = g.parent.parentElement || g.parent;
    let rest = txt(area);
    for (const o of g.opts) rest = rest.replace(txt(o), ' ');
    const gi = groups.length;
    const options = g.opts.map((o, k) => {
      o.setAttribute('data-cb-opt', `g${gi}o${k}`);
      const wrong = tok(o, WRONG) || o.getAttribute('aria-invalid') === 'true';
      return {key: `g${gi}o${k}`, text: optText(o), wrong, right: !wrong && tok(o, RIGHT), dis: isDis(o),
              sel: tok(o, SEL) || ['aria-pressed', 'aria-checked', 'aria-selected'].some(x => o.getAttribute(x) === 'true') || !!o.querySelector('input:checked')};
    });
    groups.push({question, options, locked, dialog: !!q.closest(DIALOG),
                 covered: !g.opts.every(reachable),
                 wrongHint: /\b(incorrect|wrong answer|not quite|try again|not (quite )?right|unlucky|oops)\b/i.test(rest.slice(0, 800))});
  }

  // The button that moves the quiz on: next / reveal / see results / (for real entries) enter the draw.
  // Riddle's single-choice questions: pick an answer, then press "CHOOSE" (Radio Times).
  const NEXT = /^(next( question| step)?|continue|reveal( the)?( next)?( question)?( \d+)?|show( me)?( the)?( next)? question( \d+)?|(tap|click) (here )?to reveal|check( my| the)? answers?|submit( my| your)? answers?|confirm( my)?( answer)?|choose( (this|my|your))?( answer)?|lock (it |answer )?in|(see|show|get|view|reveal) (my |your |the )?(results?|score)|finish( the)?( quiz)?|done|ok|start( the)? quiz|begin( the)? quiz|let'?s go)!?$/i;
  const ENTER = /^(enter( now| here)?|enter( the)?( prize)? (draw|competition|giveaway)|claim( your)?( prize| entry)?|complete (your )?(prize draw )?entry|go to( the)? (entry|form|draw))!?$/i;
  const RETRY = /^(retry|try again|have another go|another go|go again|try another answer)!?$/i;
  const QUIZY = /question|quiz|reveal|result|score|answer/i;
  const fy = focusEl ? focusEl.getBoundingClientRect().top + scrollY : scrollY + innerHeight / 3;
  let next = null, nextScore = -1e9, retry = null;
  for (const b of document.querySelectorAll('button, a, [role=button], input[type=button], input[type=submit]')) {
    if (b.closest('[data-cb-opt]') || !vis(b) || b.closest(OFF) || entryForm(b)) continue;
    if (b.disabled || b.getAttribute('aria-disabled') === 'true' || !reachable(b)) continue;
    const t = clean(b.innerText || b.value || '');
    if (RETRY.test(t)) { if (!retry) retry = b; continue; }
    const isNext = NEXT.test(t), isEnter = ENTER.test(t);
    if (!isNext && !isEnter) continue;
    const href = b.tagName === 'A' ? (b.getAttribute('href') || '') : '';
    const realLink = !!href && !/^(#|javascript:)/i.test(href);
    const offsite = realLink && new URL(b.href, location.href).host !== location.host;
    if (isEnter && !isNext && dryRun && !realLink) continue;  // might be a one-click entry: dry runs only follow links
    if (isNext && !isEnter && offsite) continue;
    let s = 0;
    if (QUIZY.test(t)) s += 3;
    if (isEnter) s += 2;
    if (b.closest(DIALOG)) s += 2;
    const by = b.getBoundingClientRect().top + scrollY;
    s -= Math.abs(by - fy) / 800;
    if (focusEl && by < fy - 50) s -= 2;  // above (behind) the question just answered
    if (s > nextScore) { next = b; nextScore = s; }
  }
  let nextLabel = null, retryLabel = null;
  if (next) { next.setAttribute('data-cb-next', '1'); nextLabel = clean(next.innerText || next.value || '').slice(0, 60) || 'next'; }
  if (retry) { retry.setAttribute('data-cb-retry', '1'); retryLabel = clean(retry.innerText || retry.value || '').slice(0, 60); }
  return {groups, next: nextLabel, retry: retryLabel, quizNext: !!nextLabel && QUIZY.test(nextLabel)};
}
"""

# A third-party embed (e.g. a Riddle entry form) held back until the visitor allows that specific content.
JS_EMBED_CONSENT = "() => {\n" + JS_HELPERS + r"""
  const vis = __cbVis, txt = __cbTxt;
  const ph = /want to see this content|content (is )?(provided|hosted|supplied) by|this content is (blocked|hidden|not available)|to (view|see|load|display) this content|enable (third[- ]party )?(cookies|content)|requires your consent|consent to (load|display|show)/i;
  const btn = /^(accept( and| &) continue|accept|allow|allow (and|&) continue|allow content|show content|load content|enable|enable content|i agree|agree)$/i;
  for (const el of document.querySelectorAll('div, section, aside, figure, p')) {
    if (!vis(el)) continue;
    const t = txt(el);
    if (t.length > 700 || !ph.test(t)) continue;
    let host = el;
    for (let i = 0; i < 4 && host; i++) {
      const b = Array.from(host.querySelectorAll('button, a, [role=button]')).find(x => vis(x) && btn.test(txt(x)));
      if (b) { b.scrollIntoView({block: 'center'}); document.querySelectorAll('[data-cb-cookie]').forEach(e => e.removeAttribute('data-cb-cookie')); b.setAttribute('data-cb-cookie', '1'); return txt(b); }
      host = host.parentElement;
    }
  }
  return null;
}
"""

# Close marketing pop-ups / sticky bars that sit on top of the submit button (but never the form's own dialog).
JS_CLOSE_POPUPS = "() => {\n" + JS_HELPERS + r"""
  const vis = __cbVis, txt = __cbTxt;
  const sub = __cbOne('[data-cb-submit="1"]');
  const hostOf = b => b.closest('[role=dialog], [aria-modal=true], [class*=modal i], [class*=popup i], [class*=klaviyo i], [class*=overlay i], form') || b.parentElement;
  const safe = b => { const h = hostOf(b); return !(sub && h && __cbContains(h, sub)); };
  let n = 0;
  const sels = ['[aria-label*="close" i]', '[title*="close" i]', '.klaviyo-close-form', 'button.close', '.close-button',
                '.modal-close', '[class*="close-btn" i]', '[class*="closebutton" i]', '[data-testid*="close" i]'];
  for (const s of sels) for (const b of document.querySelectorAll(s)) { if (vis(b) && safe(b)) { try { b.click(); n++; } catch (e) {} } }
  const words = /^(no thanks|no,? thanks|not now|maybe later|close|dismiss|Ã—|âœ•|x)$/i;
  for (const b of document.querySelectorAll('button, a, [role=button]')) {
    if (vis(b) && safe(b) && words.test(txt(b))) { try { b.click(); n++; } catch (e) {} }
  }
  return n;
}
"""

# Last resort when a covering element swallows real clicks: activate the button directly (as its own script would).
# A script click, not form.requestSubmit(): Warren James checks and sends its entry from the button's own click handler,
# and a bare form submission skipped it (the page came back with "Please enter your email address...").
JS_CLICK_MARKED = "() => {\n" + JS_HELPERS + r"""
  const b = __cbOne('[data-cb-submit="1"]');
  if (!b) return false;
  try { b.click(); return true; } catch (e) {}
  if (b.form && (b.type || '').toLowerCase() === 'submit' && b.form.requestSubmit) {
    try { b.form.requestSubmit(b); return true; } catch (e) {}
  }
  return false;
}
"""

# A marketing pop-up drawn in its own full-screen <iframe> (Warren James' Attentive "Sign up via text") covers the
# submit button, with its close button out of reach inside the frame: hide that layer, as closing it would. Only a
# layer fixed over the page that holds nothing compbot filled in - never the entry form's own dialog.
JS_UNCOVER = "() => {\n" + JS_HELPERS + r"""
  const b = __cbOne('[data-cb-submit="1"]');
  if (!b) return 0;
  let n = 0;
  for (let i = 0; i < 3; i++) {
    b.scrollIntoView({block: 'center'});
    const r = b.getBoundingClientRect();
    const top = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
    if (!top || top === b || b.contains(top) || top.contains(b)) break;
    let layer = null;
    for (let p = top; p && p !== document.body && p !== document.documentElement; p = p.parentElement) {
      if (getComputedStyle(p).position === 'fixed') layer = p;
    }
    if (!layer || layer.contains(b) || layer.querySelector('[data-cb-idx]')) break;
    layer.style.setProperty('display', 'none', 'important');
    n++;
  }
  return n;
}
"""

# Leave the last-filled field so forms that react on "change"/"blur" (conditional fields) update.
JS_BLUR = "() => { const a = document.activeElement; if (a && a !== document.body && a.blur) a.blur(); return true; }"

# Load lazy iframes now (an entry form is often a lazily-loaded embed further down the page).
JS_PRIME_IFRAMES = r"""
() => {
  const fs = Array.from(document.querySelectorAll('iframe'));
  for (const f of fs) { try { if (f.loading === 'lazy') f.loading = 'eager'; } catch (e) {} }
  for (const f of fs) { try { f.scrollIntoView({block: 'center'}); } catch (e) {} }
  window.scrollTo(0, 0);
  return fs.length;
}
"""

SUCCESS_RE = re.compile(
    r"thank(?:s| you)\b.{0,40}\b(?:enter|entry|entering|taking part|submitting|submission|signing up|subscrib|"
    r"registering|participat|joining)|(?:entry|submission|details) (?:has been |have been |was )?(?:received|"
    r"submitted|confirmed|successful|complete)|you(?:'re| are| have been) (?:now )?(?:entered|in the (?:prize )?draw|"
    r"successfully|subscribed|on the list)|successfully (?:entered|submitted|subscribed|registered|signed up)|good luck|"
    r"check your (?:e-?mail|inbox)|we(?:'ve| have) (?:received|got) your|confirmation e-?mail|you(?:'re| are) in\b|"
    r"almost there|nearly there|almost finished|please confirm your (?:e-?mail|subscription|sign[- ]?up|entry|address)|"
    r"thanks for signing up|thank you for subscribing|"
    r"welcome to the (?:club|list|family|community)|subscription (?:is )?confirmed|thank you!?$|"
    # Muddy Stilettos: "Huzzah, you have now entered!"; Leeds List: "Your form has been successfully received";
    # Google Forms: "Your response has been recorded".
    r"you(?:'ve| have) (?:now |successfully |been ){1,3}entered|(?:your|the) (?:form|entry|submission|response|answers?|"
    r"details) (?:has |have |was |were |is )?(?:been )?(?:successfully )?(?:received|recorded|submitted|sent)|"
    # Referral widgets (Viral Loops, Gleam...) swap the form for "share your link for more entries" once you're in;
    # TaylorMade's next page offers "an extra ten (10) bonus entries" for a survey (only text new after sending counts).
    r"share (?:your|this) (?:unique |personal |referral )*link|(?:earn|get|unlock) (?:more|extra|bonus) entries|"
    r"\b(?:extra|more) (?:\w+ )?(?:\(\d+\) )?bonus entr(?:y|ies)\b|\bwant (?:\w+ )?(?:extra |more )?bonus entr(?:y|ies)|"
    # Free Spin Daily's wheel, once spun: "You have won 10 entries".
    r"you(?:'ve| have) won (?:an?|one|two|three|four|five|ten|\d+) (?:extra |bonus )?entr(?:y|ies)\b|"
    # Contact Form 7's standard reply (Love It!): "Thank you for your message. It has been sent."
    r"thank(?:s| you) for your message\.? (?:it|this) has been sent",
    re.I | re.M)
ALREADY_RE = re.compile(
    r"already (?:been )?entered|already (?:subscribed|registered|signed up|a subscriber)|only (?:one|1) entry|you "
    r"have already|duplicate entry|already taken part|already on (?:our|the) list|"
    # Fife (its server's reply): "This email has already been used to enter this competition."
    r"already been used to enter|(?:e-?mail|address|entry) (?:address )?(?:has )?already been (?:used|entered|submitted)",
    re.I)
ERROR_RE = re.compile(
    r"(?:is|are) required|this field is required|please (?:enter|fill|complete|select|check|provide|tick|accept|answer)|"
    r"\binvalid\b|not (?:a )?valid|something went wrong|please try again|must (?:be|accept|agree)|error", re.I)
# Errors that can't be mere instructions on the next page of a form ("please complete the tick boxes below").
HARD_ERROR_RE = re.compile(r"\binvalid\b|not (?:a )?valid|something went wrong|please try again|\berror\b", re.I)
CLOSED_RE = re.compile(
    r"(?:competition|promotion|prize draw|giveaway|this comp\w*) (?:is |has )?(?:now )?(?:closed|ended|finished)|"
    r"no longer (?:accepting|open|available)|entries (?:are|have) (?:now )?closed|has now closed|this competition "
    r"has expired|"
    # DHL InMotion: "Start the quiz" opens a box headed "Closed": "You've missed this competition."
    r"you(?:['\u2019]ve| have)? missed (?:out on )?(?:this|the) (?:competition|comp|giveaway|prize draw|promotion|contest)",
    re.I)
# The link is a page about the competition (its rules, past winners) rather than its entry form: SheerLuxe's
# /competition-winners, Future plc's /competition-rules/. Only said when there's no form on the page.
WRONG_PAGE_PATH_RE = re.compile(
    r"(?:^|/)(?:(?:competition|comp|contest|giveaway|promotion|promo|prize[-_]?draw|official|entry|game|website|site|"
    r"full|our|past|previous|recent|latest)[-_])?(?P<what>rules|terms(?:[-_](?:and|&|of)[-_](?:conditions|use|service))?|"
    r"t-?and-?cs?|tandcs?|privacy(?:[-_](?:policy|notice))?|cookies?[-_](?:policy|notice)|winners?(?:[-_]list)?)"
    r"(?:\.[a-z]{2,5})?/?$", re.I)
# The entry form is only for signed-in members (Living North, The Lady, Delia): nothing to fill in until you sign in.
LOGIN_WALL_RE = re.compile(
    r"you (?:need|have|must) (?:to )?(?:be )?(?:log(?:ged)? ?in|sign(?:ed)? ?in)|"
    # Make Me A Winner's pop-up on pressing "Enter for free": "Oops, you don't appear to be signed in."
    r"you (?:don['\u2019]?t|do not) (?:appear|seem) to be (?:log(?:ged)? ?in|sign(?:ed)? ?in)|"
    r"(?:log ?in|sign ?in|logged in|signed in)\b[^.\n]{0,60}?\bto (?:enter|view (?:the|this) (?:form|"
    r"competition|question)|see (?:the|this) (?:form|question|competition)|take part|access (?:the|this) (?:form|"
    r"competition))|"
    # McLaren: "This is for McLaren Racing Club members only. Join today and unlock..."
    r"\b(?:is|are) (?:only )?for (?:[\w&'\u2019-]+ ){0,4}members only\b|\bmembers[- ]only (?:competition|content|"
    r"area|giveaway|prize draw)s?\b|\bonly (?:open|available) to (?:registered |signed[- ]in )?members\b|"
    # LoveReading: "Our free to enter prize draws are open to registered users. Registration is free and easy."
    r"\b(?:open|available) (?:only )?to registered (?:users|members|customers)\b|\bregistered (?:users|members) only\b|"
    # Global's WIN: "How to enter / Step 1 / Sign in with your global iD or UK mobile number." (Not "Step 1 - Log in to
    # Instagram": that's a social media entry.)
    r"\bstep\s*1\b\W{0,5}(?:log ?in|sign ?in)\b(?![^.\n]{0,40}\b(?:instagram|facebook|tiktok|twitter|threads|x)\b)",
    re.I)
# Sites that sell entries (Make Me A Winner, Global's WIN): even the free entry goes through the site's basket and
# checkout, which need you signed in. Only said when there's no form on the page, and only when the free entry itself
# sits beside the basket button (a shop's "Add to basket" under its products isn't one).
BASKET_ENTRY_RE = re.compile(
    r"\b(?:free entr(?:y|ies)|no purchase necessary)\b[\s\S]{0,120}?\badd to (?:basket|cart|bag)\b|"
    r"\badd to (?:basket|cart|bag)\b[\s\S]{0,120}?\b(?:free entr(?:y|ies)|no purchase necessary)\b|"
    r"\bselect (?:your|the number of) entries\b", re.I)
# A page with no form that says where you do enter instead: a social media post, an app, or a poster's QR code
# (Toddle About: "Comment on Facebook Post to Enter"; Hits Radio: "Download the app now!"; Cadbury: "scan the QR code").
SOCIAL_ENTRY_RE = re.compile(
    r"\b(?:comment|like|share|reply|tag (?:a|your) friends?)\b[^.\n]{0,40}\b(?:on|under|to)\b[^.\n]{0,25}\b(?:facebook|"
    r"instagram|tiktok|twitter|threads|x) (?:post|page|account|video|reel)\b|\bto enter[^.\n]{0,40}\b(?:facebook|instagram|"
    r"tiktok)\b|\benter (?:via|on|through|in) (?:our |the )?(?:facebook|instagram|tiktok|app)\b|\bdownload (?:the|our) "
    r"(?:[\w-]+ )?app (?:now|to (?:enter|play|take part))\b|\b(?:enter|entries|play) (?:only )?(?:via|in|through) (?:the|"
    r"our) (?:[\w-]+ )?app\b|\bscan the qr code\b", re.I)
# The site's own bot check turned the entry down after it was sent (seen in its message or its server's reply).
CAPTCHA_REFUSAL_RE = re.compile(
    r"unable to verify (?:the )?re-?captcha|re-?captcha v?\d? ?(?:test|check|verification) failed|verify that you are "
    r"not a robot|failed to validate (?:the )?captcha|not a valid captcha|captcha (?:verification|validation|check) "
    r"failed|could not (?:verify|confirm) your entry|invalid captcha|"
    # Formstack (The Times): "ERROR: The security code does not match." is its hidden reCAPTCHA saying no.
    r"security code (?:does not|doesn't|did not|didn't) match|(?:incorrect|invalid|wrong) (?:security|verification) "
    r"code", re.I)
BOT_REFUSAL_RE = re.compile(r"seem(?:s)? like spam|flagged as spam|marked as spam|spam (?:filter|protection|check)", re.I)
# A pressed button still saying it's working ("Sending...", "Entering..."): give the site longer.
BUSY_RE = re.compile(r"^(?:sending|submitting|entering|loading|processing|please wait|working|saving|solving captcha|"
                     r"verifying|checking)\b|(?:\.\.\.|\u2026)$", re.I)
# A submit button held back by a bot check that's still "working" (SheerLuxe's Turnstile: "Solving captcha...").
CAPTCHA_BUSY_RE = re.compile(r"captcha|verifying|checking (?:you|your browser)|are you (?:a )?human|robot", re.I)
CAPTCHA_BUTTON_WAIT_S = 15  # how long a button held by a bot check gets to come free
BUSY_WAIT_S = 20            # how long a "Sending..." button gets after the usual wait

MAX_FORM_PAGES = 20  # multi-page forms and quizzes (one question per page: SurveyMonkey's Revive Retreats ran past 9)


# --------------------------------------------------------------------------- helpers

def _pause(page, seconds: float) -> None:
    """Wait while letting Playwright keep processing events (so the live view keeps streaming)."""
    try:
        page.wait_for_timeout(seconds * 1000)
    except Exception:  # noqa: BLE001
        time.sleep(seconds)


class LiveView:
    """Streams the browser's screen (Chrome DevTools screencast) to shared memory for the GUI's Live page.

    Only ever *watched*: frames are JPEGs written to LIVE_DIR (tmpfs, no disk wear); nothing can be controlled.
    """

    def __init__(self, context, enabled: bool, title: str = ""):
        self.context, self.enabled, self.title = context, enabled, title
        self.cdp = None
        self.page = None
        self.dir = get_config().live_dir
        if enabled:
            try:
                self.dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                self.enabled = False

    def attach(self, page) -> None:
        if not self.enabled or page is self.page:
            return
        self.detach()
        try:
            self.cdp = self.context.new_cdp_session(page)
            self.cdp.on("Page.screencastFrame", self._frame)
            self.cdp.send("Page.startScreencast", {"format": "jpeg", "quality": 55, "maxWidth": 1100,
                                                   "maxHeight": 1400, "everyNthFrame": 1})
            self.page = page
        except Exception as exc:  # noqa: BLE001
            log.debug("live view unavailable: %s", exc)
            self.cdp = None

    def _frame(self, params: dict) -> None:
        try:
            tmp = self.dir / "frame.jpg.tmp"
            tmp.write_bytes(base64.b64decode(params["data"]))
            os.replace(tmp, self.dir / "frame.jpg")
        except Exception:  # noqa: BLE001
            pass
        try:
            self.cdp.send("Page.screencastFrameAck", {"sessionId": params["sessionId"]})
        except Exception:  # noqa: BLE001
            pass

    def status(self, phase: str, result: str | None = None) -> None:
        if not self.enabled:
            return
        try:
            url = self.page.url if self.page else ""
        except Exception:  # noqa: BLE001
            url = ""
        data = {"phase": phase[:300], "url": url[:500], "title": self.title[:200], "updated": time.time(),
                "result": result}
        try:
            tmp = self.dir / "status.json.tmp"
            tmp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(tmp, self.dir / "status.json")
        except Exception:  # noqa: BLE001
            pass

    def detach(self) -> None:
        if self.cdp is not None:
            try:
                self.cdp.send("Page.stopScreencast")
                self.cdp.detach()
            except Exception:  # noqa: BLE001
                pass
        self.cdp, self.page = None, None


class _LiveSteps(list):
    """The attempt's step log; each new step is also shown on the Live page."""

    def __init__(self, live: LiveView):
        super().__init__()
        self.live = live

    def append(self, item) -> None:
        super().append(item)
        self.live.status(str(item))

def _all_frames(page):
    # Frames that never navigated (e.g. lazy-loaded iframes off-screen) have no URL and no JS context;
    # evaluating in them waits forever, so leave them out.
    return [f for f in page.frames if not f.is_detached() and f.url]


EVAL_TIMEOUT_MS = 10000


def _safe_eval(frame, script, arg=None, default=None):
    """Run one of our page scripts with a hard timeout (frame.evaluate itself has none)."""
    try:
        wrapped = f"(_root, __arg) => ({script})(__arg)"
        return frame.locator(":root").evaluate(wrapped, arg, timeout=EVAL_TIMEOUT_MS)
    except Exception as exc:  # noqa: BLE001
        log.debug("evaluate failed in %s: %s", getattr(frame, "url", "?"), exc)
        return default


def _page_text(page) -> str:
    parts = []
    for fr in _all_frames(page):
        t = _safe_eval(fr, JS_PAGE_TEXT, default="")
        if t:
            parts.append(t)
    return "\n".join(parts)


# The page's visible text, plus what's shown inside web-component widgets (body.innerText leaves shadow roots out,
# so a widget's "Thanks for joining!" would otherwise go unseen).
JS_PAGE_TEXT = r"""
() => {
  const parts = [document.body ? document.body.innerText : ''];
  const walk = r => {
    for (const h of r.querySelectorAll('*')) {
      if (!h.shadowRoot) continue;
      for (const c of h.shadowRoot.children) {
        if (/^(STYLE|SCRIPT|LINK|TEMPLATE)$/.test(c.tagName)) continue;
        if (c.checkVisibility ? !c.checkVisibility() : !c.getClientRects().length) continue;
        const t = c.innerText;
        if (t && t.trim()) parts.push(t);
      }
      walk(h.shadowRoot);
    }
  };
  walk(document);
  return parts.join('\n');
}
"""

# A real click's fallback for elements our scripts marked, wherever they are (inside shadow roots too).
JS_CLICK_SEL = "(sel) => {\n" + JS_HELPERS + r"""
  const b = __cbOne(sel);
  if (b) b.click();
  return !!b;
}
"""


def _click_marked(frame, attr: str = "data-cb-cookie") -> bool:
    """Click the element our page script marked, with a real (trusted) click; fall back to a script click."""
    loc = frame.locator(f'[{attr}="1"]').first
    try:
        loc.click(timeout=4000)
        return True
    except Exception:  # noqa: BLE001
        return bool(_safe_eval(frame, JS_CLICK_SEL, f'[{attr}="1"]', default=False))


def dismiss_cookies(page, accept: bool = False) -> list[str]:
    """Answer cookie banners: refuse where the banner lets you (accept=True on the second try, see enter())."""
    clicked = []
    for _ in range(2):
        found = False
        for fr in _all_frames(page):
            r = _safe_eval(fr, JS_COOKIES, accept)
            if r and _click_marked(fr):
                clicked.append(str(r))
                found = True
        if found:
            _pause(page, 1.2)
        else:
            break
    return clicked


REJECTED_COOKIES_RE = re.compile(r"reject|decline|necessary|essential|refuse|deny|disagree|do not consent|without accept",
                                 re.I)


def _age_ok(ctx: Ctx | None) -> bool:
    """Whether to say yes to "Are you over 18?": always, unless the profile's date of birth says otherwise."""
    from datetime import date

    try:
        dob = date.fromisoformat(str((ctx.profile if ctx else {}).get("dob") or "").strip())
    except ValueError:
        return True
    today = date.today()
    return (today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))) >= 18


def answer_age_gate(page, ctx: Ctx | None) -> str | None:
    """Answer an "Are you over 18?" pop-up covering the page, as you would."""
    if not _age_ok(ctx):
        return None
    for fr in _all_frames(page):
        label = _safe_eval(fr, JS_AGE_GATE)
        if label and _click_marked(fr):
            _pause(page, 1.0)
            return str(label)
    return None


# Challenge frames, checked from outside the page too: Cloudflare Turnstile draws its frame inside a *closed* shadow
# root, which no page script can see into (Meribel).
CHALLENGE_FRAME_RE = [
    (re.compile(r"challenges\.cloudflare\.com/.*turnstile|challenges\.cloudflare\.com/cdn-cgi/challenge-platform/.*/"
                r"(?:turnstile|managed)", re.I), "Cloudflare Turnstile"),
    (re.compile(r"hcaptcha\.com/.*(?:frame=challenge|frame=checkbox)", re.I), "hCaptcha"),
    (re.compile(r"recaptcha/(?:api2|enterprise)/bframe", re.I), "reCAPTCHA challenge"),
    (re.compile(r"recaptcha/(?:api2|enterprise)/anchor(?!.*size=invisible)", re.I), "reCAPTCHA checkbox"),
]


def _challenge_frame(page) -> str | None:
    for fr in page.frames:
        try:
            url = fr.url or ""
            label = next((lab for rx, lab in CHALLENGE_FRAME_RE if rx.search(url)), None)
            if not label or fr.is_detached():
                continue
            el = fr.frame_element()
            box = el.bounding_box()
            # reCAPTCHA parks its challenge frame off-page and hidden until it's needed (invisible reCAPTCHA).
            if box and box["width"] >= 30 and box["height"] >= 30 and box["y"] + box["height"] > 0 and \
                    box["x"] + box["width"] > 0 and el.is_visible():
                return label
        except Exception:  # noqa: BLE001
            continue
    return None


def detect_captcha(page) -> str | None:
    for fr in _all_frames(page):
        r = _safe_eval(fr, JS_CAPTCHA)
        if r:
            return r
    return _challenge_frame(page)


ENTRY_HEADING_RE = re.compile(
    r"enter (?:this|the|our) (?:competition|comp|prize draw|giveaway|draw)|entry form|enter (?:now|here) to win|"
    r"competition entry|enter (?:the )?competition|how to enter|to enter", re.I)
NEWSLETTER_RE = re.compile(
    r"newsletter|subscribe|mailing ?list|sign up (?:for|to) (?:our|the)|straight to your inbox|latest .{0,40}inbox|"
    r"klaviyo|mailchimp|mc-embedded", re.I)
CONSENT_FORM_RE = re.compile(
    r"cookie|consent|gdpr|onetrust|didomi|cookiebot|sp_message|privacy[- _]?(?:settings|preferences|centre|center|"
    r"manager)|manage (?:your )?(?:preferences|consent)", re.I)
CONSENT_TEXT_RE = re.compile(r"\s*(?:we (?:use|value)|this (?:site|website) uses) (?:cookies|your privacy)", re.I)


def _score_container(c: dict, ctx: Ctx | None = None) -> float:
    fields = c.get("fields") or []
    if not fields:
        return -100
    s = min(len(fields), 15)
    if c.get("hasPassword"):
        s -= 25
    joined = " ".join((f.get("label", "") + " " + f.get("name", "") + " " + f.get("placeholder", "") + " " +
                       f.get("type", "")).lower() for f in fields)
    if re.search(r"e-?mail", joined):
        s += 6
    if re.search(r"name", joined):
        s += 2
    if any(re.search(r"enter|submit|send|sign ?up|subscribe|register|join|count me in|take part|win|next", t, re.I)
           for t in c.get("submitTexts", [])):
        s += 3
    if re.search(r"competition|prize|giveaway|\bwin\b|enter|draw", c.get("text", ""), re.I):
        s += 2
    if ENTRY_HEADING_RE.search(c.get("heading", "") + " " + c.get("text", "")[:400]):
        s += 6
    if ctx and ctx.answers and any(re.search(r"answer|question|\?\s*\*?$", f.get("label", ""), re.I) for f in fields):
        s += 6
    newsletterish = NEWSLETTER_RE.search(c.get("meta", "") + " " + c.get("heading", "") + " " + c.get("text", "")[:300])
    if newsletterish:
        s -= 1 if (ctx and ctx.is_newsletter) else 6
    if c.get("inFooter"):
        # For newsletter competitions the footer sign-up is often the entry itself.
        s -= 2 if (ctx and ctx.is_newsletter and newsletterish) else 6
    if c.get("inPopup") and newsletterish and not (ctx and ctx.is_newsletter):
        s -= 4  # a "Sign up for early access" pop-up (Turtle Mat's Klaviyo) isn't the competition
    if CONSENT_FORM_RE.search(c.get("meta", "") + " " + c.get("heading", "")) or CONSENT_TEXT_RE.match(
            c.get("text", "")[:200]):
        s -= 50  # cookie / privacy-preference dialogs are never the entry form
    if len(fields) == 1 and re.search(r"search|^q$", fields[0].get("name", "") + " " + fields[0].get("type", ""), re.I):
        s -= 25
    if all(f.get("type") == "checkbox" for f in fields):
        s -= 8  # just tick boxes (e.g. "I've read the rules" before a quiz): not an entry form on its own
    if not c.get("isForm"):
        s -= 1
    return s


def find_best_form(page, ctx: Ctx | None = None, gen: int = 0) -> tuple[object, dict, float] | None:
    best = None
    for i, fr in enumerate(_all_frames(page)):
        containers = _safe_eval(fr, JS_EXTRACT, f"g{gen}f{i}_", default=[]) or []
        for c in containers:
            sc = _score_container(c, ctx)
            if best is None or sc > best[2]:
                best = (fr, c, sc)
    return best


def _newsletter_only(c: dict, ctx: Ctx | None) -> bool:
    """A newsletter sign-up that doesn't say it's the competition entry (for a non-newsletter comp)."""
    if ctx and ctx.is_newsletter:
        return False
    head = c.get("heading", "") + " " + c.get("text", "")[:400]
    return bool(NEWSLETTER_RE.search(c.get("meta", "") + " " + head)) and not ENTRY_HEADING_RE.search(head) and not (
        ctx and ctx.answers and any(re.search(r"answer|question|\?\s*\*?$", f.get("label", ""), re.I)
                                    for f in c.get("fields", [])))


WIDGET_FRAME_RE = re.compile(
    r"^https?://(?:[a-z0-9-]+\.)*(gleam\.io|rafflecopter\.com|woobox\.com|viralsweep\.com|kingsumo\.com|sweepwidget\.com|"
    r"upviral\.com|wishpond\.com|shortstack\.(?:com|page)|promosimple\.com|vyper\.io|easypromosapp\.com|"
    r"giveawaytools\.com)/", re.I)
JS_WIDGET_LINKS = r"""() => Array.from(document.querySelectorAll('iframe[src], a.e-widget[href], a[href*="gleam.io/"][class*=widget i]'))
  .map(e => e.src || e.href || '').filter(Boolean).slice(0, 20)"""
WIDGET_NAMES = {"gleam.io": "Gleam", "rafflecopter.com": "Rafflecopter", "woobox.com": "Woobox",
                "viralsweep.com": "ViralSweep", "kingsumo.com": "KingSumo", "sweepwidget.com": "SweepWidget",
                "upviral.com": "UpViral", "wishpond.com": "Wishpond", "shortstack.com": "ShortStack",
                "shortstack.page": "ShortStack", "promosimple.com": "PromoSimple", "vyper.io": "Vyper",
                "easypromosapp.com": "Easypromos", "giveawaytools.com": "Giveaway Tools"}
# A blog's own comment form (WordPress: <form id="commentform" class="comment-form" action=".../wp-comments-post.php">).
COMMENT_FORM_RE = re.compile(r"commentform|comment-form|wp-comments-post|comment-respond", re.I)
JS_ALL_LINKS = "() => Array.from(document.querySelectorAll('a[href]')).map(a => a.href).filter(Boolean).slice(0, 500)"
JS_CLEAR_STORAGE = "() => { try { localStorage.clear(); sessionStorage.clear(); } catch (e) {} return true; }"
# Every field compbot has read on the page so far (they carry data-cb-idx), to tell forms already there before a
# click from ones the click brought up.
JS_SEEN_IDX = "() => {\n" + JS_HELPERS + r"""
  return __cbAll(document, '[data-cb-idx]').map(e => e.getAttribute('data-cb-idx'));
}
"""
# Whether a field compbot filled is still on screen (a one-question-at-a-time form moves on by itself).
# A drawn tick box's state, read from its hidden input (or its box's class).
JS_TOGGLE_STATE = "(id) => {\n" + JS_HELPERS + r"""
  const hid = __cbOne('#' + CSS.escape(id));
  if (!hid) return false;
  const box = hid.parentElement;
  return /^(1|true|on|yes|checked)$/i.test(hid.value || '') || !!(box && /(^|\s)(checked|active|selected|ticked)(\s|$)/i.test(box.className || ''));
}
"""
JS_FIELD_SHOWN = "(idx) => {\n" + JS_HELPERS + r"""
  const e = __cbOne(`[data-cb-idx="${idx}"]`);
  if (!e) return false;
  return __cbShown(e);
}
"""

# Whether the button marked [data-cb-submit] belongs with these fields: it's in no form, or in the form holding them.
JS_SUBMIT_BESIDE = "(idxs) => {\n" + JS_HELPERS + r"""
  const b = __cbOne('[data-cb-submit="1"]');
  if (!b) return false;
  const f = b.form || __cbClosest(b, 'form');
  if (!f) return true;
  return idxs.some(i => { const e = __cbOne(`[data-cb-idx="${i}"]`); return !!e && __cbContains(f, e); });
}
"""


def _sentence_at(text: str, start: int, end: int) -> str:
    """The sentence (or line) around a match, for quoting in a result."""
    a = max(text.rfind(".", 0, start), text.rfind("\n", 0, start)) + 1
    ends = [i for i in (text.find(".", end), text.find("\n", end)) if i != -1]
    b = min(ends) + 1 if ends else len(text)
    return " ".join(text[a:b].split())[:160]


def _widget_host(page) -> str | None:
    """The giveaway widget (Gleam, Rafflecopter...) a page's entry lives in: you sign in on the widget to enter."""
    urls = [fr.url for fr in page.frames if fr.url]
    for fr in _all_frames(page):
        urls += _safe_eval(fr, JS_WIDGET_LINKS, default=[]) or []
    for u in urls:
        m = WIDGET_FRAME_RE.match(u or "")
        if m:
            return m.group(1).lower()
    return None


def _closed_said(text: str) -> str | None:
    """'Page says the competition has closed' with the page's own words, if the page says so."""
    m = CLOSED_RE.search(text)
    return f"Page says the competition has closed (\u201c{_sentence_at(text, m.start(), m.end())}\u201d)" if m else None


def _why_not_enterable(page) -> tuple[str, str] | None:
    """(result, message) when the page itself says why it can't be entered here: closed, a giveaway widget, or a
    sign-in wall. None if it doesn't say."""
    text = _page_text(page)
    closed = _closed_said(text)
    if closed:
        return "closed", closed
    widget = _widget_host(page)
    if widget:
        return "widget", (f"The entry is a {WIDGET_NAMES.get(widget, widget)} widget, which needs you to sign in or "
                          "complete its steps - enter it yourself")
    login = LOGIN_WALL_RE.search(text)
    if login:
        said = _sentence_at(text, login.start(), login.end())
        return "login", f"Only signed-in members can enter (\u201c{said}\u201d) - sign in and enter it yourself"
    return None


def _refresh_container(frame, done_idx: set[str], prefix: str) -> dict | None:
    """Re-read the form we're filling (same frame) to pick up fields revealed by earlier answers."""
    for c in _safe_eval(frame, JS_EXTRACT, prefix, default=[]) or []:
        ids = {f["idx"] for f in c.get("fields", [])}
        ids |= {o.get("idx") for f in c.get("fields", []) for o in (f.get("options") or []) if o.get("idx")}
        if ids & done_idx:
            return c
    return None


def _appeared_by_itself(page, frame, ctx: Ctx | None, done_idx: set[str], seen_before: set[str], container: dict,
                        gen: list[int]) -> dict | None:
    """One question at a time (Typeform, Great British Life): picking an answer brings up the next question by
    itself, and there's no button to press until the end. The form whose fields have come up since filling began,
    if any - never one that was already on the page, the same form redrawn, nor a newsletter or other pop-up."""
    sig = _form_sig(container)
    for _ in range(3):
        _pause(page, 1.2)
        gen[0] += 1
        found = []
        for c in _safe_eval(frame, JS_EXTRACT, f"g{gen[0]}n_", default=[]) or []:
            new = [f for f in c.get("fields", []) if f["idx"] not in done_idx and f["idx"] not in seen_before]
            # Never a pop-up that came up meanwhile (a "10% off" sign-up): the next question replaces the last one.
            if (not new or c.get("inPopup") or _score_container(c, ctx) <= -20 or _newsletter_only(c, ctx)
                    or _same_form(_form_sig(c), sig)):
                continue
            found.append(c)
        if found:
            return max(found, key=lambda c: _score_container(c, ctx))
    return None


def _no_submit(n_filled: int, url: str, page_url: str) -> str:
    """Why nothing was sent when no submit button turned up (lower case, to follow 'Dry run: ')."""
    if n_filled:
        return f"filled {n_filled} fields, but couldn't find the submit button"
    moved = urlparse(page_url).path.rstrip("/") != urlparse(url).path.rstrip("/")
    return ("no entry form found - the only form on the page has nothing to fill in" +
            (f" (the link now opens {page_url[:150]}, so the competition may have ended)" if moved else ""))


def _own_next_page(frame, container: dict, done_idx: set[str], prefix: str) -> dict | None:
    """The <form> we just sent, re-read: returned if it now shows fields we haven't filled (its next page)."""
    fid = container.get("formId")
    if not fid:
        return None
    for c in _safe_eval(frame, JS_EXTRACT, prefix, default=[]) or []:
        if c.get("formId") == fid and any(f["idx"] not in done_idx for f in c.get("fields", [])):
            return c
    return None


def _form_sig(container: dict) -> frozenset:
    # Name *and* label: quiz pages often reuse one field name for every question.
    return frozenset((f.get("type", ""), (f.get("name") or "").strip().lower(),
                      (f.get("label") or f.get("placeholder") or "").strip().lower()[:60])
                     for f in container.get("fields", []))


def _same_form(a: frozenset, b: frozenset) -> bool:
    if not a or not b:
        return False
    return len(a & b) / min(len(a), len(b)) >= 0.6


JS_MAIN_TEXT = r"""() => { const m = document.querySelector('main, article, [role=main]') || document.body;
  return m ? m.innerText.replace(/\n{3,}/g, '\n\n').slice(0, 12000) : ''; }"""
# Quiz questions that link to where their answer is (Johansens: "QUESTION 1: How many bedrooms are there at Taj 51
# Buckingham Gate...? Click here for a hint >>>", to the hotel's page): the links, and the question each sits beside.
JS_HINT_LINKS = r"""() => {
  const out = [], seen = new Set(), here = location.href.split('#')[0];
  for (const a of document.querySelectorAll('a[href]')) {
    const t = (a.innerText || a.textContent || a.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim();
    if (!t || t.length > 80 || !/\b(hints?|clues?)\b/i.test(t)) continue;
    if (a.closest('header, nav, footer, aside, [role=navigation], [role=banner], [role=contentinfo]')) continue;
    let href = '';
    try { href = new URL(a.getAttribute('href'), location.href).href.split('#')[0]; } catch (e) { continue; }
    if (!/^https?:/i.test(href) || href === here || seen.has(href)) continue;
    const box = a.closest('p, li, td, h2, h3, h4, h5, div') || a.parentElement;
    let about = box ? (box.innerText || '').replace(/\s+/g, ' ').trim() : '';
    // A link on a line of its own: its question is the line before.
    if (box && about.length < t.length + 5) {
      const prev = box.previousElementSibling;
      const pt = prev ? (prev.innerText || '').replace(/\s+/g, ' ').trim() : '';
      if (pt && pt.length <= 400) about = pt + ' ' + t;
    }
    // Only a link beside a question ("Hints & Tips" in a menu isn't one).
    if (about.length > 400 || about === t || !/\?|\bquestion\b|\bq\s*\d/i.test(about)) continue;
    seen.add(href);
    out.push({href, about});
    if (out.length >= 4) break;
  }
  return out;
}"""
MAX_HINT_LINKS = 4
MAX_HINT_PAGES = 3
HINT_PAGE_TIMEOUT_MS = 15000
HINT_EXCERPT_CHARS = 900
# The whole hints block: the AI sees only the first 7000 characters, and the competition page's own text comes next.
HINT_BLOCK_CHARS = 2500
HINT_STOPWORDS = frozenset(
    "about above after also answer answers been click competition could does from have here hint hints into many much "
    "please question questions should than that their there these they this those what when where which while whose "
    "will with would your".split())
AI_QUESTION_NOTES = ("question with no known answer", "required choice with no known answer")
# A question about you or your taste ("Which The Light venue is your local cinema?", "WHICH LATTE ARE YOU?") has no
# right answer for the second check to find, and it kept turning reasonable answers down.
PREFERENCE_Q_RE = re.compile(
    r"\byour (?:local|nearest|favou?rite|preferred|go-?to|ideal|dream|perfect)\b|\bwhich\b.{0,40}\bare you\b|"
    r"\bwhat(?:'s|\u2019s| is) your (?:favou?rite|preferred)\b|\bwould you (?:most )?(?:like|prefer|choose|pick)\b|"
    r"\bdo you (?:prefer|like|love)\b|"
    # Falcon Enamelware: "Check your top five prizes for a chance to win one item on your list."
    r"\byour top (?:\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten)\b", re.I)
# A guessing competition: nobody knows the answer until the draw (Dutch Barn: "You've tasted our Secret Santa Mystery
# Vodka, now guess the flavour", in a box labelled "Make your guess"), so a sensible guess is the entry.
GUESS_Q_RE = re.compile(r"\byour (?:best )?guess\b|\bmake a guess\b|\bguess (?:the|which|how|who|where|our)\b", re.I)
# "Please enter your answer to QUESTION 1": the box only says which question; the page says what it is.
NUMBERED_ANSWER_RE = re.compile(
    r"\banswer\b[^?\n]{0,25}?\b(?:question|q)\s*(?:no\.?\s*|number\s*|#\s*)?(\d{1,2})\b|"
    r"^\W*(?:question|q|answer)\s*(?:no\.?\s*|number\s*|#\s*)?(\d{1,2})\W*$", re.I)
# Facts about your life the AI can only make up: income, work, family, pets, home, car, insurance, which companies you
# use, whether you follow or subscribe. SurveyMonkey's Revive Retreats survey asked "What is your total household
# income?" and the AI answered "Under £20,000" (100% sure). These never go to the AI: a required one comes to you.
PERSONAL_FACT_Q_RE = re.compile(
    r"\b(?:household |annual |your )?(?:income|salary|earnings)\b|\bemployment status\b|\boccupation\b|"
    r"\bjob title\b|\b(?:marital|relationship) status\b|\bdo you have (?:any |a |an )?(?:children|kids|grandchildren|"
    r"pets?|cats?|dogs?|car|vehicle|mortgage|pension)\b|\bhow many (?:children|kids|pets|people live|cars)\b|"
    r"\b(?:are you|do you)\b.{0,30}\b(?:home ?owner|own your (?:home|house)|rent|renting|tenant)\b|"
    r"\b(?:insurance|mot|contract|policy|subscription)\b.{0,30}\b(?:renew|due|expire|end)s?\b|"
    r"\bwhen (?:does|is|do) your\b|\bwhich (?:bank|energy (?:supplier|provider)|mobile network|broadband|"
    r"supermarket)\b.{0,30}\b(?:use|with|are you)\b|\bare you (?:a|an) (?:\w+ ){0,4}(?:member|subscriber|"
    r"follower|customer|reader)\b|\b(?:have|did) you (?:ever )?(?:attended|bought|purchased|stayed|visited|been)\b",
    re.I)
WORD_LIMIT_RE = re.compile(r"(\d{1,3})\s*words?|(ten|fifteen|twenty|twenty[- ]five|thirty|fifty)\s*words?", re.I)
WORD_NUMS = {"ten": 10, "fifteen": 15, "twenty": 20, "twenty five": 25, "twenty-five": 25, "thirty": 30, "fifty": 50}


def _echoes_label(answer: str, f: Field) -> bool:
    a = normalise(answer).strip(" ?*")
    return bool(a) and a in {normalise(x).strip(" ?*") for x in (f.label, clean_label(f.label), f.placeholder,
                                                                  f.aria) if x}


def _missing_profile_note(plan: list) -> str | None:
    """'Couldn't fill: Your telephone number (profile has no phone)' when compbot left boxes empty only because your
    profile has no answer for them, else None: the form waiting on one of those is yours to finish."""
    missing = [(f, a) for f, a in plan if a.kind == "skip" and a.note.startswith("profile has no")]
    if not missing:
        return None
    return "Couldn't fill: " + "; ".join(f"{f.human_label} ({a.note})" for f, a in missing)


# The page's own help text taken for an answer (BeMoto: "When does your Motorbike Insurance renew?" got "If you're not
# sure on the exact date, you can use the first of the month.").
HINT_ANSWER_RE = re.compile(r"^(?:if you|please\b|you (?:can|may|should|must|will|need)\b|enter\b|type\b|select\b|"
                            r"choose\b|click\b|tap\b|note\b)|\bif you(?:'re| are) not sure\b|\byou can use\b", re.I)
MONTH_WORD_RE = re.compile(r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\b", re.I)


def _not_an_answer(answer: str, f: Field, question: str) -> str | None:
    """Why an AI answer for a box to type into isn't an answer at all, else None."""
    if HINT_ANSWER_RE.search(answer.strip()):
        return "the answer is the page's own instructions, not an answer"
    if (re.match(r"\s*when\b", question, re.I) or f.type == "date") and not (
            re.search(r"\d", answer) or MONTH_WORD_RE.search(answer)):
        return "a date was asked for and the answer isn't one"
    return None


def _numbered_question(label: str, page_text: str) -> str | None:
    """The question a box labelled only by its number ("your answer to QUESTION 1") answers, read off the page."""
    m = NUMBERED_ANSWER_RE.search(label or "")
    if not m:
        return None
    n = m.group(1) or m.group(2)
    q = re.search(rf"\b(?:question|q)\s*{n}\s*[:.)\-\u2013\u2014]\s*([^\n?]{{5,300}}\?)", page_text or "", re.I)
    return q.group(1).strip() if q else None


def _hint_excerpt(text: str, about: str, limit: int = HINT_EXCERPT_CHARS) -> str:
    """The lines of a hint page about its question. A word on few lines (bedrooms) counts for more than one on many
    (the hotel's name), and a short line keeps the lines either side of it (a fact sheet puts "Number of Bedrooms" and
    "86" on lines of their own). With nothing in common, the page's opening."""
    lines = [ln.strip()[:300] for ln in (text or "").splitlines() if ln.strip()]
    low = [ln.lower() for ln in lines]
    words = set()
    for w in re.findall(r"[a-z0-9]{4,}", (about or "").lower()):
        if w in HINT_STOPWORDS:
            continue
        w = w[:-1] if w.endswith("s") and not w.endswith("ss") else w
        if len(w) >= 4:
            words.add(w)
    df = {w: sum(1 for ln in low if w in ln) for w in words}
    score = [sum(1 / df[w] for w in words if df[w] and w in ln) for ln in low]
    keep: set[int] = set()
    size = 0
    for i in sorted((i for i, s in enumerate(score) if s > 0), key=lambda i: -score[i]):
        for j in ((i - 1, i, i + 1) if len(lines[i]) <= 80 else (i,)):
            if 0 <= j < len(lines) and j not in keep and size + len(lines[j]) <= limit:
                keep.add(j)
                size += len(lines[j]) + 1
        if size >= limit:
            break
    if not keep:
        return "\n".join(lines)[:limit]
    return "\n".join(lines[j] for j in sorted(keep))


def _close_quietly(p) -> None:
    try:
        p.close()
    except Exception:  # noqa: BLE001
        pass


MAX_HINT_REDIRECTS = 8


def _hint_route(route) -> None:
    """The hint tab's guard for the pages it opens. Playwright routes only the first request of a redirect chain and
    lets the browser follow the rest unchecked, so the tab's pages (and frames) are fetched one hop at a time here,
    each address checked before it's asked for: a hint link can't take the tab to an address on your network."""
    req = route.request
    url = req.url
    if not is_public_url(url, allow_inline=True):
        route.abort("blockedbyclient")
        return
    if not req.is_navigation_request():
        route.continue_()
        return
    try:
        resp = route.fetch(max_redirects=0)
        for _ in range(MAX_HINT_REDIRECTS):
            loc = resp.headers.get("location")
            if not (300 <= resp.status < 400 and loc):
                route.fulfill(response=resp)
                return
            url = urljoin(url, loc)
            if not is_public_url(url):
                log.info("hint page redirect to a non-public address refused: %s", url[:200])
                break
            resp = req.frame.page.context.request.get(url, headers=req.headers, max_redirects=0)
        route.abort("blockedbyclient")
    except Exception as exc:  # noqa: BLE001
        log.debug("hint page fetch failed for %s: %s", url, exc)
        try:
            route.abort("failed")
        except Exception:  # noqa: BLE001
            pass


def _read_hint_page(context, url: str) -> str:
    """A hint page's text, read in a tab of its own (the entry page and its half-filled form are left alone). Any
    pop-up it opens is closed with it, so the new-tab check after a click still counts only the entry's own tabs."""
    before = list(context.pages)
    try:
        hp = context.new_page()
        hp.on("popup", _close_quietly)
        hp.route("**/*", _hint_route)
        hp.goto(url, wait_until="domcontentloaded", timeout=HINT_PAGE_TIMEOUT_MS)
        _wait_settle(hp, 4000)
        if not is_public_url(hp.url):
            return ""
        # The whole page: a hotel's facts ("Number of Bedrooms 86") can sit outside its <main>.
        return _safe_eval(hp.main_frame, JS_PAGE_TEXT, default="") or ""
    except Exception as exc:  # noqa: BLE001
        log.debug("couldn't read hint page %s: %s", url, exc)
        return ""
    finally:
        for p in list(context.pages):
            if all(p is not q for q in before):
                _close_quietly(p)


def _hint_context(page, frame, details: dict | None) -> str:
    """The hint links beside the page's questions, and what the hint pages say, for the AI. Read once per page.

    Social media hint links aren't opened (they want a sign-in): their address often is the hint (an Instagram
    account's name). Only public addresses are opened, as for every page compbot visits."""
    cache = (details or {}).get("hints")
    if not (isinstance(cache, dict) and cache.get("page") == page.url):
        links: list[dict] = []
        frames = [frame] + ([page.main_frame] if frame is not page.main_frame else [])
        for fr in frames:
            for h in _safe_eval(fr, JS_HINT_LINKS, default=None) or []:
                url = str(h.get("href") or "")[:500]
                if url and len(links) < MAX_HINT_LINKS and all(url != x["url"] for x in links):
                    links.append({"url": url, "about": str(h.get("about") or "")[:300]})
        opened = 0
        for h in links:
            if opened >= MAX_HINT_PAGES or registrable_domain(h["url"]) in SOCIAL_DOMAINS or not is_public_url(h["url"]):
                continue
            opened += 1
            text = _read_hint_page(page.context, h["url"])
            if text:
                h["excerpt"] = _hint_excerpt(text, h["about"])
        cache = {"page": page.url, "links": links}
        if details is not None:
            details["hints"] = cache
    parts = []
    for h in cache["links"]:
        parts.append(f"Hint link beside \u201c{h['about'][:300]}\u201d: {h['url']}")
        if h.get("excerpt"):
            parts.append("That hint page says:\n" + h["excerpt"])
    if not parts:
        return ""
    return ("HINTS LINKED FROM THE COMPETITION PAGE\n" + "\n".join(parts))[:HINT_BLOCK_CHARS]


def _page_context(page, frame) -> str:
    text = _safe_eval(page.main_frame, JS_MAIN_TEXT, default="") or ""
    if frame is not page.main_frame:  # form inside an embed: its own text matters too
        text = (_safe_eval(frame, JS_MAIN_TEXT, default="") or "") + "\n\n" + text
    return text


def _ai_record(record: dict, res: dict) -> dict:
    """Add an AI answer (and any web look-up behind it) to the record shown on the competition page."""
    record.update(answer=res["answer"], confidence=res["confidence"], source=res["source"], reason=res["reason"])
    s = res.get("search")
    if s:
        record.update(searched=s["query"], web_sources=s["sources"])
        if s.get("error"):
            record["search_error"] = s["error"][:200]
    return record


def _ai_fill(page, frame, plan, settings: dict, comp_context: dict, details: dict):
    """Ask the AI about competition questions the listing didn't answer (and, if allowed, tie-breakers)."""
    min_conf = int(settings.get("ai_min_confidence", 75) or 0)
    page_text = own_text = None
    out = []
    for f, a in plan:
        is_q = (a.kind == "unknown" and a.note in AI_QUESTION_NOTES) or (
            a.kind == "skip" and a.note == "question with no known answer")
        if is_q and settings.get("ai_answers", True):
            if page_text is None:
                own_text = _page_context(page, frame)
                hints = _hint_context(page, frame, details)
                # Hints first, kept short: the AI is shown only the start of the text, and the page itself comes next.
                page_text = hints + "\n\n" + own_text if hints else own_text
            options = [o.get("text", "") for o in f.options if not is_placeholder_option(o)] if f.options else None
            question = f.human_label if len(f.human_label) > 6 else (f.context[:300] or f.human_label)
            question = _numbered_question(question, own_text) or question
            if PERSONAL_FACT_Q_RE.search(question):
                # A fact about your life (income, job, family, pets, home...): the AI could only make it up.
                details.setdefault("ai", []).append({"question": question[:200], "options": (options or [])[:12],
                                                     "used": False, "reason": "a question about you - not asked"})
                if a.kind == "unknown":
                    a = Action("unknown", note="a question about you that compbot won't guess")
                out.append((f, a))
                continue
            res = llm.answer_with_lookup(question, options, page_text, comp_context, settings, min_conf)
            record = {"question": question[:200], "options": (options or [])[:12]}
            if res:
                _ai_record(record, res)["used"] = False
            if res and res["answer"] and not options and _echoes_label(res["answer"], f):
                # "Full name" typed into the Full name box: the AI read the label, not a question.
                record.update(used=False, reason="the answer only repeats the box's label")
                details.setdefault("ai", []).append(record)
                if a.kind == "unknown":
                    a = Action("unknown", note="AI only repeated the box's label")
                out.append((f, a))
                continue
            why_not = _not_an_answer(res["answer"], f, question) if res and res["answer"] and not options else None
            if why_not:
                record.update(used=False, reason=why_not)
                details.setdefault("ai", []).append(record)
                if a.kind == "unknown":
                    a = Action("unknown", note=f"AI had no answer ({why_not})")
                out.append((f, a))
                continue
            if (res and res["answer"] and res["confidence"] >= min_conf and settings.get("ai_double_check", True)
                    and not PREFERENCE_Q_RE.search(question)):
                check = llm.verify_answer(question, res["answer"], options, page_text, settings,
                                          web_results=res.get("web_results"))
                if check:
                    record["check"] = check["verdict"]
                if check and check["verdict"] == "incorrect":
                    record.update(used=False, reason=f"second check disagreed: {check['reason'][:150]}")
                    details.setdefault("ai", []).append(record)
                    if a.kind == "unknown":
                        a = Action("unknown", note=f"AI answer \u201c{res['answer'][:40]}\u201d failed its second check")
                    out.append((f, a))
                    continue
            if res and res["answer"] and res["confidence"] >= min_conf:
                note = f"AI: \u201c{res['answer'][:60]}\u201d ({res['confidence']}% sure, from {res['source']})"
                if options:
                    o = choose_option(f.options, [res["answer"]], threshold=80)
                    if o:
                        a = Action("radio" if f.tag == "radio" else "select", o.get("idx") or o.get("value"),
                                   source="ai", note=note)
                else:
                    value = res["answer"][: f.maxlength] if f.maxlength else res["answer"]
                    a = Action("fill", value, source="ai", note=note)
                record["used"] = a.source == "ai"
            elif res and a.kind == "unknown":
                looked = " even after a web search" if res.get("search") else ""
                a = Action("unknown", note=f"AI wasn't sure enough ({res['confidence']}% < {min_conf}%){looked}"
                           if res["answer"] else f"AI couldn't work out the answer{looked}")
            details.setdefault("ai", []).append(record)
        elif a.kind == "unknown" and a.note == "creative / tie-breaker answer" and settings.get("ai_tiebreakers"):
            m = WORD_LIMIT_RE.search(f.human_label + " " + f.context[:200])
            limit = int(m.group(1)) if m and m.group(1) else WORD_NUMS.get((m.group(2) or "").lower(), 25) if m else 25
            text = llm.write_tiebreaker(f.human_label, comp_context, max(5, min(limit, 60)), settings)
            if text:
                a = Action("fill", text[: f.maxlength] if f.maxlength else text, source="ai", note="AI-written tie-breaker")
                details.setdefault("ai", []).append({"question": f.human_label[:200], "answer": text, "used": True,
                                                     "source": "written", "confidence": None})
        out.append((f, a))
    if page_text is not None and settings.get("ai_answers", True):
        out = [(f, _ai_guess(f, a, page_text, own_text, comp_context, settings, details)) for f, a in out]
    return out


def _ai_guess(f: Field, a: Action, page_text: str, own_text: str, comp_context: dict, settings: dict,
              details: dict) -> Action:
    """A guessing competition's box the AI couldn't answer (it won't guess a fact): its best guess is the entry.
    Only when the box itself asks for a guess: the words around it can belong to another box's question."""
    if a.kind != "unknown" or f.options or not (a.note in AI_QUESTION_NOTES or a.note.startswith("AI ")):
        return a
    label = f.human_label if len(f.human_label) > 6 else (f.context[:300] or f.human_label)
    numbered = _numbered_question(label, own_text)
    question = numbered or label
    # The box's own words only: a short label's fallback (the text around it) can be another box's question.
    if not (GUESS_Q_RE.search(f.human_label) or (numbered and GUESS_Q_RE.search(numbered))) or \
            PERSONAL_FACT_Q_RE.search(question):
        return a
    guess = llm.make_guess(question, page_text, comp_context, settings)
    record = {"question": question[:200], "answer": guess, "used": False, "source": "guess", "confidence": None}
    if not guess or _echoes_label(guess, f) or _not_an_answer(guess, f, question):
        details.setdefault("ai", []).append(dict(record, reason="no usable guess"))
        return a
    details.setdefault("ai", []).append(dict(record, used=True, reason="a guessing competition: the AI's best guess"))
    return Action("fill", guess[: f.maxlength] if f.maxlength else guess, source="ai",
                  note=f"AI guess: \u201c{guess[:60]}\u201d (a guessing competition)")


REQUIRED_ERR_RE = re.compile(
    r"(?:field|this|option|selection) is required|required field|please (?:select|choose|tick|check|complete|fill)|"
    r"must (?:select|choose|tick|agree|accept|be checked)|select at least one|at least one (?:option|box)|"
    r"please (?:fix|correct) (?:the )?(?:following )?errors", re.I)


def _required_fixes(container: dict, ai_records: list | None = None) -> list[tuple[Field, Action]]:
    """After a 'this field is required' error: sensible choices for groups compbot left untouched."""
    from collections import defaultdict

    fields = _to_fields(container)
    fixes: list[tuple[Field, Action]] = []
    note = "site said this was required"
    groups: dict[str, list[Field]] = defaultdict(list)
    for f in fields:
        # Tick boxes answering one question share a name, or (TaylorMade's "What type of apparel are you interested
        # in?", no names) the question above them.
        key = f.name or (("q:" + normalise(f.context)[:120]) if f.context and len(normalise(f.label).split()) <= 4 else "")
        if f.tag == "input" and f.type == "checkbox" and key:
            groups[key].append(f)
    for fs in groups.values():
        if len(fs) < 2 or any(f.checked for f in fs):
            continue
        labels = [normalise(f.label) for f in fs]
        if any(THIRD_PARTY_RE.search(lb) for lb in labels):
            continue
        pick = next((f for f, lb in zip(fs, labels) if lb in ("email", "e mail", "by email")), fs[0])
        fixes.append((pick, Action("check", source="rule", note=note)))
    for f in fields:
        if f.tag == "radio" and not f.checked:
            if looks_like_question(f):
                # A quiz question: picking the first answer would only be a guess. But if the AI answered it and only
                # its second check doubted the answer, that answer beats sending the form with the question blank
                # (Doctor Who Magazine: "Ashley Carter" was right).
                rec = next((r for r in ai_records or [] if r.get("answer") and (r.get("confidence") or 0) >= 80
                            and normalise(str(r.get("question", ""))) == normalise(f.human_label[:200])), None)
                o = choose_option(f.options, [rec["answer"]], threshold=80) if rec else None
                if o:
                    fixes.append((f, Action("radio", o.get("idx") or o.get("value"), source="ai",
                                            note=f"{note}: the AI's answer, though its second check doubted it")))
                continue
            o = next((o for o in f.options if not is_placeholder_option(o)), None)
            if o:
                fixes.append((f, Action("radio", o.get("idx") or o.get("value"), source="rule", note=note)))
        elif f.tag == "input" and f.type == "checkbox" and f.required and not f.checked and len(groups.get(f.name, [])) < 2:
            if not THIRD_PARTY_RE.search(normalise(f.label)):
                fixes.append((f, Action("check", source="rule", note=note)))
    return fixes


def _button_label(loc) -> str:
    try:
        return (loc.inner_text(timeout=1500) or loc.get_attribute("value", timeout=1500) or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def _await_enabled(page, loc) -> str | None:
    """None once the marked submit button can be pressed. A button held back by a bot check that's still working
    ("Solving captcha...") gets CAPTCHA_BUTTON_WAIT_S to come free, then it's a CAPTCHA for you; any other
    disabled button gets a few seconds (it's usually waiting for a field compbot didn't recognise)."""
    try:
        if not loc.is_disabled(timeout=2000):
            return None
    except Exception:  # noqa: BLE001
        return None
    label = _button_label(loc)
    if CAPTCHA_BUSY_RE.search(label):
        deadline = time.time() + CAPTCHA_BUTTON_WAIT_S
        while time.time() < deadline:
            _pause(page, 1.0)
            try:
                if not loc.is_disabled(timeout=1500):
                    return None
            except Exception:  # noqa: BLE001
                return None
        return (f"captcha: the form's bot check never finished, so its button stayed held "
                f"(\u201c{(_button_label(loc) or label)[:60]}\u201d)")
    _pause(page, 2.5)
    try:
        if not loc.is_disabled(timeout=2000):
            return None
    except Exception:  # noqa: BLE001
        return None
    return "failed: the submit button stayed disabled (a required field probably wasn't recognised)"


JS_FIELD_VALUE = "(idx) => {\n" + JS_HELPERS + r"""
  const e = __cbOne(`[data-cb-idx="${idx}"]`);
  return e && 'value' in e ? String(e.value || '') : null;
}
"""


def _click_submit(page, frame, refill=None) -> str:
    """Click the marked submit button; cope with pop-ups/sticky bars covering it. Returns how it was pressed.
    `refill()` puts back boxes that emptied while pop-ups were being closed, and returns their labels."""
    loc = frame.locator('[data-cb-submit="1"]').first
    held = _await_enabled(page, loc)
    if held:
        return held
    try:
        loc.click(timeout=6000)
        return "click"
    except Exception as exc:  # noqa: BLE001
        first_error = str(exc).splitlines()[0][:200]
        # Playwright says what was in the way: "<div id="ccc-overlay"></div> ... intercepts pointer events".
        cover = next((ln.strip() for ln in str(exc).splitlines() if "intercepts pointer events" in ln), "")
    try:
        page.keyboard.press("Escape")
    except Exception:  # noqa: BLE001
        pass
    dismiss_cookies(page)  # a cookie banner that arrived late (Great British Chefs)
    for fr in _all_frames(page):
        _safe_eval(fr, JS_CLOSE_POPUPS)
    _pause(page, 0.8)
    hidden = _safe_eval(frame, JS_UNCOVER, default=0)
    # Warren James' form came back blank by now (its boxes emptied), so it was sent empty: fill them in again first.
    refilled = refill() if refill else []
    note = (" (hid a pop-up layer over the button)" if hidden else "") + (
        f" (filled in {', '.join(refilled)[:120]} again: the boxes had emptied)" if refilled else "")
    try:
        loc.click(timeout=4000)
        return "clicked after closing a pop-up" + note
    except Exception:  # noqa: BLE001
        pass
    if _safe_eval(frame, JS_CLICK_MARKED, default=False):
        return "pressed directly (the button was covered by a pop-up)" + note
    return f"failed: {first_error}" + (f" - in the way: {cover[:200]}" if cover else "")


def _click_sel(frame, selector: str, timeout: int = 4000) -> bool:
    """Real click on an element our scripts marked; a script click if something covers it."""
    try:
        frame.locator(selector).first.click(timeout=timeout)
        return True
    except Exception:  # noqa: BLE001
        return bool(_safe_eval(frame, JS_CLICK_SEL, selector, default=False))


def _click_follow(context, page, frame, selector: str, live, wait_s: float = 1.2):
    """Click, then follow the click into a new tab if it opened one (e.g. 'Enter the prize draw' links)."""
    n_pages = len(context.pages)
    ok = _click_sel(frame, selector, timeout=5000)
    _pause(page, wait_s)
    if len(context.pages) > n_pages:
        page = context.pages[-1]
        live.attach(page)
        try:
            page.wait_for_load_state("domcontentloaded", timeout=15000)
        except Exception:  # noqa: BLE001
            pass
        _wait_settle(page, 6000)
        dismiss_cookies(page)
    return page, ok


def _tick_gate(page, frame) -> bool:
    """Tick the 'I've read the rules' box that unlocks a start button (a real click on the box itself)."""
    loc = frame.locator('[data-cb-gate="1"]').first
    try:
        loc.check(timeout=4000)
        ok = True
    except Exception:  # noqa: BLE001
        ok = bool(_safe_eval(frame, "() => {\n" + JS_HELPERS + "\n const c = __cbOne('[data-cb-gate=\"1\"]'); if (!c) return false;"
                                    " if (!c.checked) c.click(); if (!c.checked) { c.checked = true;"
                                    " c.dispatchEvent(new Event('input', {bubbles: true}));"
                                    " c.dispatchEvent(new Event('change', {bubbles: true})); } return c.checked; }",
                             default=False))
    _pause(page, 0.6)
    return ok


QUIZ_MAX_ACTIONS = 100
QUIZ_BUDGET_S = 420  # a 15-question timed quiz with the AI thinking on a CPU fits; ENTRY_TIMEOUT_S is the hard cap
QUIZ_FAIL_RE = re.compile(
    r"didn'?t (?:quite )?(?:reach|qualify|score enough|get enough)|not (?:quite )?(?:qualif|enough (?:correct|right))|"
    r"you need(?:ed)? to (?:score|get) (?:at least )?\d+|better luck next time|you didn'?t make it", re.I)
_LETTER_RE = re.compile(r"^\(?([A-Ha-h])\)?[.:]?$")
_DIGITS_RE = re.compile(r"\d+")


def _quiz_scan(page, skip=None, focus=None, dry_run: bool = False):
    """Find the quiz on the page (any frame): returns (frame, scan) - scan has 'groups', 'next', 'quizNext'."""
    with_next = (None, None)
    for fr in _all_frames(page):
        s = _safe_eval(fr, JS_QUIZ_SCAN, [list(skip or []), focus, dry_run])
        if not s:
            continue
        if s.get("groups"):
            return fr, s
        if s.get("next") and with_next[0] is None:
            with_next = (fr, s)
    return with_next


def _quiz_present(scan) -> bool:
    return bool(scan and (scan.get("groups") or scan.get("quizNext")))


def _match_quiz_option(texts: list[str], candidates: list[str], fuzzy: int) -> str | None:
    """Pick the option matching an answer. Numbers must match exactly ('2,135 m' is not '2,285 m')."""
    opts = [{"text": t, "value": t} for t in texts]
    for c in candidates:
        m = _LETTER_RE.match(c.strip())
        if m and "abcdefgh".index(m.group(1).lower()) < len(texts):
            return texts["abcdefgh".index(m.group(1).lower())]
        digits = _DIGITS_RE.findall(c.replace(",", ""))
        if digits:
            same = [t for t in texts if _DIGITS_RE.findall(t.replace(",", "")) == digits]
            if len(same) == 1:
                return same[0]
            if any(_DIGITS_RE.search(t) for t in texts):
                continue  # a numeric answer that matches none (or several) of the numeric options: don't guess
        nc = normalise(c)
        for t in texts:
            if normalise(t) == nc:
                return t
        o = choose_option(opts, [c], threshold=fuzzy)
        if o:
            return o["text"]
    return None


def _quiz_order(g: dict, ctx: Ctx, settings: dict, comp_context: dict, page_text: str,
                details: dict) -> tuple[list[str], str]:
    """Options in the order to try them: the listing's answer, else the AI's pick, then the rest."""
    texts = [o["text"] for o in g["options"] if o["text"] and not o["dis"]]
    first, source = None, "a guess"
    if ctx.answers:
        first = _match_quiz_option(texts, list(ctx.answers), fuzzy=92)
        if first:
            source = "the listing's answer"
    if first is None and llm.enabled(settings) and settings.get("ai_answers", True):
        res = llm.answer_with_lookup(g["question"], texts, page_text, comp_context, settings,
                                     int(settings.get("ai_min_confidence", 75) or 0))
        rec = {"question": g["question"][:200], "options": texts[:12], "used": False}
        if res:
            _ai_record(rec, res)
            if res["answer"]:
                first = _match_quiz_option(texts, [res["answer"]], fuzzy=70)
                if first:
                    # In a click quiz a wrong pick only costs that question, so the AI's best guess is used whatever
                    # its confidence (the confidence is still logged).
                    source = f"AI, {res['confidence']}% sure"
                    rec["used"] = True
        details.setdefault("ai", []).append(rec)
    return ([first] if first else []) + [t for t in texts if t != first], source


def play_quiz(page, context, live, ctx: Ctx, settings: dict, comp_context: dict, details: dict, dry_run: bool,
              done_idx: set[str], deadline: float, gen: list[int], skip_questions: list[str] | None = None):
    """Play a click-to-answer quiz (answer tiles/buttons rather than form fields) until an entry form appears.

    Answers come from the listing (the MSE post, or another site's suggested answer), then the AI, then a guess; when
    the quiz says a pick was wrong and lets you try
    again, the next option is tried. `skip_questions` are never played (e.g. ones already on the page before the
    entry was submitted). Returns (page, best_form_or_None, summary).
    """
    steps = details["steps"]
    asked: dict[str, dict] = {}
    order: list[str] = []
    last_q: str | None = None
    last_next, streak, idle = None, 0, 0
    just_answered = False
    page_text = None
    stats = details.setdefault("quiz", {"answered": 0, "retries": 0})

    def summary(extra: str = "") -> str:
        s = f"{stats['answered']} question{'s' if stats['answered'] != 1 else ''} answered"
        if stats["retries"]:
            s += f", {stats['retries']} retr{'ies' if stats['retries'] != 1 else 'y'}"
        return s + (f"; {extra}" if extra else "")

    def form_ready():
        gen[0] += 1
        b = find_best_form(page, ctx, gen[0])
        if b and b[2] >= 4 and any(f["idx"] not in done_idx for f in b[1].get("fields", [])):
            return b
        return None

    for _ in range(QUIZ_MAX_ACTIONS):
        if time.time() > deadline:
            return page, None, summary("ran out of time")
        fr, scan = _quiz_scan(page, [q for q in order if q != last_q][-60:] + list(skip_questions or []), last_q, dry_run)
        groups = (scan or {}).get("groups") or []
        cur = next((g for g in groups if g["question"] == last_q), None)
        if cur and not cur["locked"]:
            st = asked[last_q]
            picked = st["tried"][-1]
            mine = next((o for o in cur["options"] if o["text"] == picked), None)
            wrong = st.get("retrying") or bool(mine and mine["wrong"]) or (
                cur["wrongHint"] and not any(o["right"] for o in cur["options"]))
            if wrong:
                alt = next((t for t in st["order"] if t not in st["tried"]
                            and any(o["text"] == t and not o["dis"] for o in cur["options"])), None)
                if alt and len(st["tried"]) < 6 and cur["covered"] and scan.get("retry") and not st.get("retrying"):
                    # A "wrong - retry" message sits on top of the answers: press its Retry first.
                    steps.append(f"quiz: clicked '{scan['retry']}'")
                    _click_sel(fr, '[data-cb-retry="1"]')
                    st["retrying"] = True
                    _pause(page, 1.0)
                    continue
                if alt and len(st["tried"]) < 6 and not cur["covered"]:
                    key = next(o["key"] for o in cur["options"] if o["text"] == alt)
                    if _click_sel(fr, f'[data-cb-opt="{key}"]'):
                        st["tried"].append(alt)
                        st["retrying"] = False
                        stats["retries"] += 1
                        steps.append(f"quiz: \u201c{picked[:40]}\u201d was wrong - trying \u201c{alt[:40]}\u201d")
                        idle = 0
                        just_answered = True
                        _pause(page, 1.2)
                        continue
        b = form_ready()
        if b:
            return page, b, summary()
        new = [g for g in groups if g["question"] not in asked and not g["locked"] and not g["covered"]]
        if new:
            g = next((g for g in new if g["dialog"]), new[0])
            if page_text is None:
                page_text = _page_context(page, fr)
            live.status(f"Quiz question {stats['answered'] + 1}: {g['question'][:90]}")
            opts, source = _quiz_order(g, ctx, settings, comp_context, page_text, details)
            asked[g["question"]] = {"order": opts, "tried": opts[:1]}
            order.append(g["question"])
            last_q = g["question"]
            if not opts:
                continue
            # The AI may have taken a while: the page could have re-rendered, so find the option again by its text.
            fr2, scan2 = _quiz_scan(page, [q for q in order if q != last_q][-60:], last_q, dry_run)
            g2 = next((x for x in ((scan2 or {}).get("groups") or []) if x["question"] == last_q), None)
            key = next((o["key"] for o in (g2 or {}).get("options", []) if o["text"] == opts[0]), None)
            if not key or not _click_sel(fr2, f'[data-cb-opt="{key}"]'):
                steps.append(f"quiz: couldn't click \u201c{opts[0][:40]}\u201d")
                continue
            stats["answered"] += 1
            idle = streak = 0
            just_answered = True
            steps.append(f"quiz Q{stats['answered']}: \u201c{g['question'][:90]}\u201d \u2192 \u201c{opts[0][:50]}\u201d "
                         f"({source})")
            _pause(page, 1.2)
            continue
        if scan and scan.get("next"):
            if just_answered:
                # Many quizzes move on by themselves after showing the result; pressing "Next" as well would
                # skip a question.
                just_answered = False
                _pause(page, 1.5)
                continue
            label = scan["next"]
            streak = streak + 1 if label == last_next else 1
            last_next = label
            if streak > 3:
                return page, None, summary(f"'{label}' didn't move the quiz on")
            steps.append(f"quiz: clicked '{label}'")
            live.status(f"Quiz: {label}")
            page, _ok = _click_follow(context, page, fr, '[data-cb-next="1"]', live)
            idle = 0
            continue
        idle += 1
        if idle > 4:
            break
        _pause(page, 1.5)
    return page, None, summary()


def reveal_consented_embed(page) -> str | None:
    """If the entry form is a third-party embed waiting for consent ("Want to see this content?"), allow it."""
    for fr in _all_frames(page):
        label = _safe_eval(fr, JS_EMBED_CONSENT)
        if label and _click_marked(fr):
            _pause(page, 2)
            _wait_settle(page, 8000)
            prime_iframes(page)
            return label
    return None


def prime_iframes(page) -> None:
    """Make lazily-loaded iframes load now, then give them a moment, so their forms can be found."""
    n = _safe_eval(page.main_frame, JS_PRIME_IFRAMES, default=0) or 0
    if not n:
        return
    deadline = time.time() + 6
    while time.time() < deadline and any(not f.url for f in page.frames if not f.is_detached()):
        _pause(page, 0.5)
    _wait_settle(page, 5000)


def scroll_through(page) -> None:
    """Scroll down the page like a reader would, so content that loads on view (embeds, forms) appears."""
    try:
        height = page.evaluate("() => document.body ? document.body.scrollHeight : 0") or 0
        y = 0
        while y < min(height, 30000):
            y += 900
            page.mouse.wheel(0, 900)
            _pause(page, 0.25)
        _pause(page, 1.5)
        page.evaluate("() => window.scrollTo(0, 0)")
    except Exception:  # noqa: BLE001
        pass
    _wait_settle(page, 5000)
    prime_iframes(page)


def terms_links(page) -> list[str]:
    links: list[str] = []
    for fr in _all_frames(page):
        links += _safe_eval(fr, JS_TERMS_LINKS, default=[]) or []
    return list(dict.fromkeys(links))[:3]


def fetch_terms_text(page, links: list[str] | None = None) -> str:
    links = terms_links(page) if links is None else links
    texts = []
    with guarded_client(headers={"User-Agent": get_config().user_agent}, timeout=15) as client:
        for href in links[:3]:
            try:
                resp = client.get(href)
                ctype = (resp.headers.get("content-type") or "").lower()
                if resp.is_success and "html" in ctype:
                    texts.append(BeautifulSoup(resp.text, "html.parser").get_text(" ", strip=True)[:200000])
            except Exception as exc:  # noqa: BLE001
                log.debug("terms fetch failed %s: %s", href, exc)
    return "\n".join(texts)


def _to_fields(container: dict) -> list[Field]:
    out = []
    for f in container.get("fields", []):
        out.append(Field(
            idx=f["idx"], tag=f["tag"], type=f.get("type", "text"), name=f.get("name", ""), id=f.get("id", ""),
            label=clean_label(f.get("label", "")), placeholder=f.get("placeholder", ""),
            autocomplete=f.get("autocomplete", ""),
            aria=f.get("aria", ""), required=bool(f.get("required")), options=f.get("options") or [],
            context=f.get("context", ""), maxlength=f.get("maxlength"), checked=bool(f.get("checked")),
            picker=bool(f.get("picker")), link_inside=bool(f.get("linkInside")), toggle_for=f.get("toggleFor") or "",
        ))
    return out


# A read-only date box with a calendar widget: set the date the way the widget would (flatpickr's own setDate, which
# takes the ISO date compbot gives it), else write the value with the events the page's script listens for.
# Drawn drop-down lists (Riddle's Title and quiz lists): a role=listbox box whose choices (role=option) only appear in a
# pop-up once it's clicked. Found inside the form being filled; read by opening each one.
JS_ARIA_DROPDOWNS = "([prefix, formId]) => {\n" + JS_HELPERS + r"""
  const vis = __cbVis, txt = __cbTxt;
  const root = (formId && __cbOne(`[data-cb-form="${formId}"]`)) || document;
  const out = [];
  let n = 0;
  // A search box with its list of choices right after it (Outgrow's lead forms: Gilbert's "Day of your choice"), the
  // choices only drawn once the box is clicked.
  const listAfter = b => { const l = b.nextElementSibling; return l && l.matches('[role=listbox]') ? l : null; };
  const boxes = __cbAll(root, '[role=listbox][aria-owns], [role=combobox][aria-owns], input[role=combobox][aria-autocomplete=list], input[role=combobox][aria-autocomplete=both], button[role=combobox]')
    .concat(__cbAll(root, 'input + [role=listbox]').map(l => l.previousElementSibling).filter(b => b && b.matches('input[type=search], input[type=text], input:not([type])') && !b.matches('[role=combobox]')));
  for (const box of boxes) {
    const isInput = box.tagName === 'INPUT';
    if (!vis(box) || box.tagName === 'SELECT' || (isInput && box.type !== 'text' && box.type !== 'search' && box.type !== '') || box.closest('[role=option]')) continue;
    if (box.closest('header, nav, footer, [role=navigation], [role=banner], [role=contentinfo]')) continue;  // a language picker
    const block = box.closest('.form-element-block, .form-group, .form-field, .field, li, fieldset') || box.parentElement;
    const lab = block && Array.from(block.querySelectorAll('label, legend, .form-element-label')).find(l => !box.contains(l) && txt(l));
    const label = (lab ? txt(lab) : '') || box.getAttribute('aria-label') || box.getAttribute('placeholder') || '';
    let idx = box.getAttribute('data-cb-idx');
    if (!idx) { idx = prefix + (n++); box.setAttribute('data-cb-idx', idx); }
    const cls = block && typeof block.className === 'string' ? block.className : '';
    const req = /(^|\s)required(\s|$)/.test(cls) || box.getAttribute('aria-required') === 'true' || box.required || /\*\s*$/.test(label);
    const after = isInput ? listAfter(box) : null;
    if (after && !after.id) after.id = 'cb-list-' + idx;
    // A typed-in list (react-select) shows its choice beside the box, not in it.
    const ctl = isInput ? (box.closest('[class*=control i], [class*=container i]') || box.parentElement) : box;
    const shown = isInput ? (box.value || (after ? '' : txt(ctl))) : txt(box);
    out.push({idx, label: label.slice(0, 300), shown: shown.slice(0, 300), input: isInput,
              owns: box.getAttribute('aria-owns') || box.getAttribute('aria-controls') || (after ? after.id : ''),
              chosen: !!(after && box.value), required: req, context: block ? txt(block).slice(0, 300) : ''});
  }
  return out;
}
"""
# The open pop-up's choices, marked "<box idx>_o<n>" in order (the same marks each time it's opened). "*": the box
# names no pop-up (react-select), so it's any choices showing.
JS_ARIA_OPTIONS = "([idx, owns]) => {\n" + JS_HELPERS + r"""
  const vis = __cbVis, txt = __cbTxt;
  const pop = owns && owns !== '*' ? (document.getElementById(owns) || __cbOne('#' + CSS.escape(owns))) : null;
  const opts = (pop ? __cbAll(pop, '[role=option]') : __cbAll(document, '[role=option]')).filter(o => vis(o));
  return opts.map((o, k) => { const oi = idx + '_o' + k; o.setAttribute('data-cb-idx', oi);
    return {idx: oi, text: txt(o).slice(0, 200), value: txt(o).slice(0, 200)}; });
}
"""


def _open_drawn(loc, timeout: int) -> None:
    """Click a drawn drop-down (or one of its choices). When something sits on top of it (a sign-up pop-up over
    Gilbert's form frame), focus it and send the click to it directly instead."""
    try:
        loc.click(timeout=timeout)
    except Exception:  # noqa: BLE001
        loc.focus(timeout=2000)
        loc.dispatch_event("click", timeout=2000)


def _aria_dropdowns(page, frame, container: dict, prefix: str) -> list[Field]:
    """The form's drawn drop-down lists that still need a choice, with their choices (each opened, read, closed).
    A typed-in list (react-select: TaylorMade's "Country of residence") counts only if clicking it shows choices; one
    that needs typing first (an address look-up) stays a text box."""
    out = []
    for b in _safe_eval(frame, JS_ARIA_DROPDOWNS, [prefix, container.get("formId") or ""], default=[]) or []:
        if b.get("chosen"):
            continue  # its box already holds a choice; opening it again (and pressing Escape) would clear a search box
        owns = b.get("owns") or "*"
        opts: list = []
        try:
            _open_drawn(frame.locator(f'[data-cb-idx="{b["idx"]}"]').first, 3000)
            _pause(page, 0.5)
            opts = _safe_eval(frame, JS_ARIA_OPTIONS, [b["idx"], owns], default=[]) or []
        except Exception as exc:  # noqa: BLE001
            log.debug("couldn't open drop-down %s: %s", b.get("label"), exc)
        finally:
            try:
                page.keyboard.press("Escape")
            except Exception:  # noqa: BLE001
                pass
        shown = (b.get("shown") or "").strip()
        if not opts or any(o["text"] == shown and not is_placeholder_option(o) for o in opts):
            continue  # nothing to choose from, or a choice is already made ("No selection" is no choice)
        # Riddle shows the quiz question in the list itself until an answer is picked; the label just says "Quiz question".
        if shown.endswith("?"):
            label, placeholder = shown, ""
        else:
            label, placeholder = b.get("label") or "", shown[:120]
        out.append(Field(idx=b["idx"], tag="select", type="select", label=clean_label(label), placeholder=placeholder,
                         required=bool(b.get("required")), options=opts, context=b.get("context") or "", owns=owns))
    return out


def _merge_dropdowns(fields: list[Field], drawn: list[Field]) -> list[Field]:
    """Fields with the drawn drop-downs in: one that's also a text box (react-select's input) is a list, keeping the
    text box's label, name and id ("Country of residence", id country_of_residence) when its own are missing."""
    by_idx = {f.idx: f for f in fields}
    for d in drawn:
        f = by_idx.get(d.idx)
        if f is not None:
            d.label = d.label or f.label
            d.name, d.id, d.aria = d.name or f.name, d.id or f.id, d.aria or f.aria
            d.required = d.required or f.required
            d.context = d.context or f.context
    drawn_ids = {d.idx for d in drawn}
    return [f for f in fields if f.idx not in drawn_ids] + drawn


# Jotform's widget fields live in frames of their own inside the form (terms boxes at
# <form>.jotform.com/form-widgets/terms-conditions, pickers at widgets.jotform.io/pickers/).
JOTFORM_WIDGET_RE = re.compile(r"^https://(?:[\w-]+\.)*jotform\.(?:com|eu|io|me|ca)/(?:form-widgets/|pickers/)", re.I)
JS_WIDGET_BOXES = "(prefix) => {\n" + JS_HELPERS + r"""
  const vis = __cbVis, txt = __cbTxt;
  return Array.from(document.querySelectorAll('input[type=checkbox]')).filter(c => vis(c) || (c.labels && Array.from(c.labels).some(vis)))
    .map((c, k) => { const idx = prefix + k; c.setAttribute('data-cb-idx', idx);
      const lab = (c.labels && c.labels[0]) || c.closest('label');
      return {idx, label: (txt(lab) || txt(document.body)).slice(0, 300), checked: c.checked}; });
}
"""


def _fill_widget_frames(frame, ctx: Ctx, gen: list) -> list[dict]:
    """Tick (or leave) the tick boxes in the form's Jotform widget frames, by the same rules as any tick box."""
    from .forms import map_checkbox

    done = []
    for child in list(getattr(frame, "child_frames", []) or []):
        if child.is_detached() or not JOTFORM_WIDGET_RE.match(child.url or ""):
            continue
        gen[0] += 1
        for b in _safe_eval(child, JS_WIDGET_BOXES, f"g{gen[0]}w_", default=[]) or []:
            label = b.get("label") or ""
            f = Field(idx=b["idx"], tag="input", type="checkbox", label=label, checked=bool(b.get("checked")),
                      required=bool(re.search(r"\*\s*required\b|\brequired\s*$", label, re.I)))
            a = map_checkbox(f, ctx)
            if a.kind not in ("check", "uncheck"):
                continue
            ok = _apply(child, f, a)
            done.append({"label": f.human_label, "action": a.kind, "source": a.source, "note": f"{a.note} (form widget)",
                         "ok": ok})
    return done


JS_SET_PICKER = "([idx, value]) => {\n" + JS_HELPERS + r"""
  const el = __cbOne(`[data-cb-idx="${idx}"]`);
  if (!el) return false;
  const fp = el._flatpickr || (el.previousElementSibling && el.previousElementSibling._flatpickr);
  if (fp) {
    fp.setDate(value, true, 'Y-m-d');
    if (fp.close) fp.close();
    return !!(fp.selectedDates && fp.selectedDates.length);
  }
  const ro = el.readOnly;
  el.readOnly = false;
  Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(el, value);
  el.dispatchEvent(new Event('input', {bubbles: true}));
  el.dispatchEvent(new Event('change', {bubbles: true}));
  el.readOnly = ro;
  return el.value === value;
}
"""


def _apply(frame, f: Field, a: Action) -> bool:
    loc = frame.locator(f'[data-cb-idx="{f.idx}"]').first
    try:
        if a.kind == "fill" and f.picker:
            return bool(_safe_eval(frame, JS_SET_PICKER, [f.idx, a.value or ""], default=False))
        if a.kind == "fill":
            try:
                loc.fill(a.value or "", timeout=6000)
            except Exception:  # noqa: BLE001
                loc.click(timeout=4000)
                loc.press_sequentially(a.value or "", delay=20, timeout=15000)
            return True
        if a.kind == "select" and f.owns:
            # A drawn drop-down: open it, mark its choices again (it may draw them afresh) and click the one wanted.
            _open_drawn(loc, 4000)
            time.sleep(0.4)
            _safe_eval(frame, JS_ARIA_OPTIONS, [f.idx, f.owns])
            _open_drawn(frame.locator(f'[data-cb-idx="{a.value}"]').first, 4000)
            return True
        if a.kind == "select":
            loc.select_option(value=a.value, timeout=6000)
            return True
        if a.kind == "radio":
            target = frame.locator(f'[data-cb-idx="{a.value}"]').first
            try:
                target.check(timeout=4000)
            except Exception:  # noqa: BLE001
                return bool(_safe_eval(frame, JS_SET_CHECKED, [a.value, True], default=False))
            return True
        if a.kind in ("check", "uncheck"):
            want = a.kind == "check"
            if f.checked == want:
                return True
            if f.toggle_for:
                # A drawn tick box beside a hidden input (PromoNow): click the toggle, then read the input back.
                loc.click(timeout=4000)
                time.sleep(0.3)
                return bool(_safe_eval(frame, JS_TOGGLE_STATE, f.toggle_for, default=want)) == want
            if f.link_inside:
                # A drawn tick box (role=checkbox) with its words, links and all, inside the box: a real click on its
                # middle can land on "Privacy Policy" and leave the page (Roborock). Tick the box itself.
                return bool(_safe_eval(frame, JS_SET_CHECKED, [f.idx, want], default=False))
            try:
                loc.set_checked(want, timeout=4000)
                return True
            except Exception:  # noqa: BLE001
                return bool(_safe_eval(frame, JS_SET_CHECKED, [f.idx, want], default=False))
    except Exception as exc:  # noqa: BLE001
        log.debug("apply failed for %s: %s", f.human_label, exc)
        return False
    return True


def _shot(page, path: Path) -> str | None:
    try:
        page.screenshot(path=str(path), full_page=True, type="jpeg", quality=55, timeout=20000)
        return path.name
    except Exception:  # noqa: BLE001
        try:
            page.screenshot(path=str(path), type="jpeg", quality=55, timeout=10000)
            return path.name
        except Exception:  # noqa: BLE001
            return None


def _wait_settle(page, ms: int = 8000) -> None:
    try:
        page.wait_for_load_state("networkidle", timeout=ms)
    except Exception:  # noqa: BLE001
        pass


def _busy_label(frame) -> str | None:
    """The pressed button's label while it still says it's working ("Sending...", "Entering..."), else None."""
    try:
        loc = frame.locator('[data-cb-submit="1"]').first
        if loc.count() == 0 or not loc.is_visible(timeout=1000):
            return None
        label = _button_label(loc)
        return label if label and BUSY_RE.search(label) else None
    except Exception:  # noqa: BLE001
        return None


GENERIC_SUBMIT_ERROR_RE = re.compile(r"an error occurred (?:when|while) submitting|oops,? an error occurred|error trying "
                                     r"to send your message|something went wrong", re.I)
BOT_SERVER_RE = re.compile(r"access denied|attention required|just a moment|captcha|challenge|cloudflare|incapsula|"
                           r"perimeterx|datadome|\bbots?\b", re.I)
CF7_FEEDBACK_RE = re.compile(r"/wp-json/contact-form-7/v1/contact-forms/\d+/feedback(?:[/?]|$)", re.I)
JS_BOT_SHIELD = (r"""() => !!document.querySelector('script[src*="_Incapsula_Resource"], script[src*="perimeterx" i], """
                 r"""script[src*="datadome" i], script[src*="px-cdn" i]')""")


def _bot_refusal(new_text: str, server: str, container: dict, frame) -> tuple[str, str] | None:
    """(result, message) when the site's own bot check turned the entry down after it was sent - a CAPTCHA or a block
    for you to enter by hand, not a failure to try again - else None."""
    def quote(m: re.Match, text: str) -> str:
        return " ".join(text[max(0, m.start() - 40): m.end() + 60].split())[:160]

    both = new_text + "\n" + (server or "")
    m = CAPTCHA_REFUSAL_RE.search(both)
    if m:
        return "captcha", f"The site's hidden CAPTCHA turned the entry down (\u201c{quote(m, both)}\u201d) - enter it yourself"
    m = BOT_REFUSAL_RE.search(both)
    if m:
        return "blocked", f"The site's spam filter turned the entry down (\u201c{quote(m, both)}\u201d) - enter it yourself"
    m = GENERIC_SUBMIT_ERROR_RE.search(new_text)
    if m:
        meta = (container.get("meta") or "").lower()
        if "klaviyo" in meta or "klaviyo" in (server or "").lower():
            who = "Klaviyo's sign-up form (it refuses automated browsers)"
        elif "wpcf7" in meta:
            who = "the site's spam filter (Contact Form 7)"
        elif _safe_eval(frame, JS_BOT_SHIELD, default=False):
            who = "the site's bot protection"
        else:
            who = None
        if who:
            return "blocked", f"{who[0].upper()}{who[1:]} turned the entry down (\u201c{quote(m, new_text)}\u201d) - enter it yourself"
    if server and re.search(r"HTTP (?:401|403|429) from", server) and BOT_SERVER_RE.search(server):
        return "blocked", f"The site's bot protection refused the entry ({server[:200]}) - enter it yourself"
    return None


def _reply_text(raw: str) -> str:
    """What an error reply says, readably: a JSON reply's words (any HTML in them as text), not its tokens and ids."""
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    if isinstance(data, (dict, list)):
        bits: list[str] = []

        def walk(v, key: str = "") -> None:
            if isinstance(v, dict):
                for k, x in v.items():
                    if not re.search(r"csrf|token|nonce|^id$|_id$|^key$|hash|signature", str(k), re.I):
                        walk(x, str(k))
            elif isinstance(v, list):
                for x in v:
                    walk(x, key)
            elif isinstance(v, str) and v.strip() and not re.fullmatch(r"[\w.+/=-]{24,}", v.strip()):
                bits.append(v)
            elif v is True and key:
                bits.append(key)  # {"captcha_required": true}

        walk(data)
        raw = " ".join(bits) or raw
    if "<" in raw:
        raw = re.sub(r"<(script|style)\b.*?</\1\s*>", " ", raw, flags=re.S | re.I)
        raw = html.unescape(re.sub(r"<[^>]+>", " ", raw))
    return re.sub(r"\s+", " ", raw).strip()


def _server_errors(responses: list) -> str:
    """'HTTP 403 from a.klaviyo.com/client/subscriptions: {...}' for error replies seen after submitting."""
    out = []
    for r in responses[-3:]:
        try:
            u = urlparse(r.url)
            try:
                body = _reply_text(r.text())[:220]
            except Exception:  # noqa: BLE001
                body = ""
            out.append(f"HTTP {r.status} from {u.netloc}{u.path[:60]}" + (f": {body}" if body else ""))
        except Exception:  # noqa: BLE001
            continue
    return "; ".join(out)


def _cf7_outcome(responses: list) -> tuple[str, str] | None:
    """Result from Contact Form 7 JSON replies after submit, when one is explicit."""
    for r in reversed(responses[-6:]):
        try:
            data = json.loads(r.text())
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(data, dict):
            continue
        status = str(data.get("status") or "").strip().lower()
        msg = re.sub(r"\s+", " ", html.unescape(str(data.get("message") or "")).strip())[:220]
        if not status and not msg:
            continue
        if status in ("mail_sent", "mail_sent_ok"):
            if ALREADY_RE.search(msg):
                return "entered", "Site says you've already entered"
            if SUCCESS_RE.search(msg):
                m = SUCCESS_RE.search(msg)
                return "entered", f"Confirmation seen: “{m.group(0)[:120]}”"
            shown = msg or "entry submitted"
            return "entered", f"Confirmation seen: “{shown[:120]}”"
        if status == "spam":
            if CAPTCHA_REFUSAL_RE.search(msg):
                return "captcha", f"The site's hidden CAPTCHA turned the entry down (“{msg[:160]}”) - enter it yourself"
            shown = msg or "submission flagged as spam"
            return "blocked", f"The site's spam filter turned the entry down (“{shown[:160]}”) - enter it yourself"
        if status in ("validation_failed", "acceptance_missing", "mail_failed", "aborted"):
            shown = msg or status.replace("_", " ")
            return "failed", f"Form reported a problem: “{shown[:180]}”"
    return None


# --------------------------------------------------------------------------- main entry routine

class Browser:
    """One Chromium instance reused for a whole entry run."""

    def __init__(self, http1: bool = False):
        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        # http1: some sites' HTTP/2 front ends reset automated browsers' connections (net::ERR_HTTP2_PROTOCOL_ERROR)
        # but serve the same pages over HTTP/1.1.
        args = ["--disable-dev-shm-usage"] + (["--disable-http2"] if http1 else [])
        self.browser = self._pw.chromium.launch(headless=get_config().headless, args=args)

    def close(self) -> None:
        try:
            self.browser.close()
        finally:
            self._pw.stop()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def enter(self, url: str, ctx: Ctx, settings: dict, shot_prefix: str, comp_context: dict,
              on_result=None) -> AttemptResult:
        """Enter one competition. `on_result(res)` is called as soon as the result is known, before the page is
        closed, so a caller needn't wait for the clean-up."""
        cfg = get_config()
        dry_run = settings.get("entry_mode", "dry_run") != "auto"
        res = AttemptResult(result="error")
        details: dict = {"steps": [], "fields": []}
        if not is_public_url(url):
            res.result, res.message = "blocked", f"Refused to open a non-public address: {url[:200]}"
            res.details = details
            return res
        context = self.browser.new_context(locale="en-GB", timezone_id=cfg.tz, viewport={"width": 1280, "height": 1500})
        t_start, ai_start, web_start = time.monotonic(), dict(llm.STATS), websearch.STATS["searches"]
        context.set_default_timeout(15000)
        # Untrusted pages must never reach the NAS/LAN: abort any request (incl. subresources/redirects) to them.
        context.route("**/*", lambda route: route.continue_() if is_public_url(route.request.url, allow_inline=True)
                      else route.abort("blockedbyclient"))
        page = context.new_page()
        # Server errors after we press submit (e.g. a sign-up API refusing the entry): the page itself often only says
        # "An error occurred", so keep the real reply to show with the result.
        sent_errors: list = []
        sent_cf7: list = []
        watching = [False]

        def _on_response(r) -> None:
            try:
                if watching[0] and r.request.resource_type in ("xhr", "fetch", "document"):
                    if r.status >= 400:
                        sent_errors.append(r)
                    if CF7_FEEDBACK_RE.search(r.url or ""):
                        sent_cf7.append(r)
            except Exception:  # noqa: BLE001
                pass

        context.on("response", _on_response)
        live = LiveView(context, bool(settings.get("live_view", True)), str(comp_context.get("title") or ""))
        live.attach(page)
        live.status(f"Opening {url[:120]}")
        details["steps"] = _LiveSteps(live)
        gen = [0]
        checked_urls: set[str] = set()
        quiz_deadline = time.time() + QUIZ_BUDGET_S
        play_quizzes = bool(settings.get("play_quizzes", True))
        pre_quiz_idx: set[str] = set()  # fields of a form already on the page that isn't the quiz's entry form

        def best_form():
            gen[0] += 1
            return find_best_form(page, ctx, gen[0])

        def clause_check() -> str | None:
            """Automation-ban check: page text + linked T&Cs. Re-runs whenever new T&C links have appeared
            (e.g. after scrolling or revealing the form), so a late-loading T&C link is never missed."""
            if not settings.get("respect_automation_clauses", True):
                return None
            links = terms_links(page)
            key = page.url.split("#")[0] + "|" + ",".join(sorted(links))
            if key in checked_urls:
                return None
            checked_urls.add(key)
            return find_automation_clause(_page_text(page)) or find_automation_clause(fetch_terms_text(page, links))

        def tc_blocked(where: str = "") -> AttemptResult:
            res.result = "tc_blocked"
            res.message = f"T&Cs{where} ban automated entries: \u201c{clause[:300]}\u201d"
            return res

        try:
            resp = page.goto(url, wait_until="domcontentloaded", timeout=45000)
            if resp is not None and resp.status in (401, 403, 429):
                res.result, res.message = "blocked", f"Site refused automated access (HTTP {resp.status})"
                res.final_url = page.url
                res.screenshot_before = _shot(page, cfg.screenshot_dir / f"{shot_prefix}_blocked.jpg")
                return res
            if resp is not None and resp.status == 404:
                res.result, res.message = "closed", "Competition page not found (HTTP 404)"
                return res
            _wait_settle(page)
            details["cookies"] = dismiss_cookies(page)
            gate = answer_age_gate(page, ctx)
            if gate:
                details["steps"].append(f"answered the age check ('{gate}')")
            live.status("Looking for the entry form")
            prime_iframes(page)
            res.final_url = page.url

            cap = detect_captcha(page)
            if cap == "challenge-page":
                res.result, res.message = "blocked", "Site showed a bot-check / access-denied page"
                res.screenshot_before = _shot(page, cfg.screenshot_dir / f"{shot_prefix}_blocked.jpg")
                return res

            clause = clause_check()
            if clause:
                res.result = "tc_blocked"
                res.message = f"T&Cs ban automated entries: \u201c{clause[:300]}\u201d"
                return res

            best = best_form()
            if not best or best[2] < 4:
                # Consent managers often appear late; answering them can be what loads the entry form.
                late = dismiss_cookies(page)
                if late:
                    details["cookies"] = list(details.get("cookies") or []) + late
                    prime_iframes(page)
                    best = best_form()
            if not best or best[2] < 4:
                allowed = reveal_consented_embed(page)
                if allowed:
                    details["steps"].append(f"allowed the embedded entry form ('{allowed}')")
                    if dismiss_cookies(page):
                        prime_iframes(page)
                    best = best_form()
            if not best or best[2] < 4:
                scroll_through(page)
                best = best_form()
                if best and best[2] >= 4:
                    details["steps"].append("form appeared after scrolling the page")
            if best and best[2] >= 4 and _newsletter_only(best[1], ctx):
                # The only form so far is a newsletter sign-up. The entry may be further down, drawn once it's
                # scrolled to (Radio Times' Riddle quiz, whose entry form comes after its question).
                scroll_through(page)
                prime_iframes(page)
                lower = best_form()
                if lower and lower[2] >= 4 and not _newsletter_only(lower[1], ctx):
                    best = lower
                    details["steps"].append("form appeared after scrolling the page")
                elif play_quizzes and _quiz_present(_quiz_scan(page, dry_run=dry_run)[1]):
                    # Play the quiz: its entry form comes after it. The newsletter isn't that form.
                    pre_quiz_idx |= {f["idx"] for f in best[1].get("fields", [])}
                    best = None
            if best and best[2] >= 4 and _newsletter_only(best[1], ctx):
                # The page's only form is a newsletter sign-up, and the article links to the real entry form
                # ("Click HERE to enter", Sea Angler): follow the link rather than sign up to the newsletter.
                hit = next(((fr, r) for fr in _all_frames(page) if (r := _safe_eval(fr, JS_REVEAL, [dry_run, True]))),
                           None)
                if hit:
                    fr, r = hit
                    orig_page, orig_url = page, page.url
                    page, _ok = _click_follow(context, page, fr, '[data-cb-reveal="1"]', live, wait_s=2.5)
                    _wait_settle(page, 8000)
                    dismiss_cookies(page)
                    prime_iframes(page)
                    linked = best_form()
                    if linked and linked[2] >= 4 and not _newsletter_only(linked[1], ctx):
                        best = linked
                        details["steps"].append(f"followed '{r['label']}' to the entry form (the page's own form was "
                                                "a newsletter sign-up)")
                    else:
                        if page is not orig_page:
                            page.close()
                            page = orig_page
                            live.attach(page)
                        else:
                            page.goto(orig_url, wait_until="domcontentloaded", timeout=45000)
                            _wait_settle(page)
                            dismiss_cookies(page)
                            prime_iframes(page)
                        best = best_form()
            quiz_ready = False
            if (not best or best[2] < 4) and play_quizzes:
                quiz_ready = bool((_quiz_scan(page, dry_run=dry_run)[1] or {}).get("groups"))
            if (not best or best[2] < 4) and not quiz_ready:
                # Click an "Enter now"/"Start the quiz"-style reveal. Never a submit button; in dry-run only plain
                # links and quiz/form openers. If one leads nowhere (e.g. it only scrolls), try the next-best one.
                for _attempt in range(3):
                    hit = None
                    for fr in _all_frames(page):
                        r = _safe_eval(fr, JS_REVEAL, [dry_run, False])
                        if r:
                            hit = (fr, r)
                            break
                    if not hit:
                        break
                    fr, r = hit
                    if r.get("gate"):
                        ticked = _tick_gate(page, fr)
                        details["steps"].append(f"ticked '{r['gate'][:80]}' to unlock '{r['label']}'" if ticked
                                                else f"couldn't tick '{r['gate'][:80]}'")
                    details["steps"].append(f"clicked '{r['label']}'")
                    before_click = page.url
                    page, _ok = _click_follow(context, page, fr, '[data-cb-reveal="1"]', live, wait_s=2.5)
                    _wait_settle(page, 6000)
                    dismiss_cookies(page)
                    clause = clause_check()
                    if clause:
                        return tc_blocked()
                    best = best_form()
                    if (not best or best[2] < 4) and page.url.split("#")[0] != before_click.split("#")[0]:
                        _pause(page, 3)  # a page reached through the link can be slow to draw its form
                        prime_iframes(page)
                        best = best_form()
                    if best and best[2] >= 4:
                        break
                    if play_quizzes and _quiz_present(_quiz_scan(page, dry_run=dry_run)[1]):
                        break
            quiz_summary = None
            if (not best or best[2] < 4) and play_quizzes:
                _qf, qscan = _quiz_scan(page, dry_run=dry_run)
                if _quiz_present(qscan):
                    live.status("Playing the quiz")
                    page, qbest, quiz_summary = play_quiz(page, context, live, ctx, settings, comp_context, details,
                                                          dry_run, set(pre_quiz_idx), quiz_deadline, gen)
                    details["steps"].append(f"quiz: {quiz_summary}")
                    if qbest:
                        best = qbest
                        details["steps"].append("the entry form appeared after the quiz")
            if (not best or best[2] < 4) and quiz_summary is None and any(
                    REJECTED_COOKIES_RE.search(str(c)) for c in details.get("cookies") or []):
                # Some sites only load their competition embed for visitors who accept cookies. Start again with a
                # clean slate (this browser is thrown away after this entry), accept, and look once more.
                live.status("No entry form - trying again with cookies accepted")
                accepted: list[str] = []
                try:
                    context.clear_cookies()
                    for fr in _all_frames(page):
                        _safe_eval(fr, JS_CLEAR_STORAGE)
                    page.goto(url, wait_until="domcontentloaded", timeout=45000)
                    _wait_settle(page)
                    accepted = dismiss_cookies(page, accept=True)
                except Exception as exc:  # noqa: BLE001
                    log.debug("cookie-accept retry failed for %s: %s", url, exc)
                if accepted:
                    details["cookies"] = list(details.get("cookies") or []) + [f"accepted: {a}" for a in accepted]
                    answer_age_gate(page, ctx)
                    prime_iframes(page)
                    best = best_form()
                    if (not best or best[2] < 4) and reveal_consented_embed(page):
                        best = best_form()
                    if not best or best[2] < 4:
                        scroll_through(page)
                        best = best_form()
                    if not best or best[2] < 4:
                        hit = next(((fr, r) for fr in _all_frames(page)
                                    if (r := _safe_eval(fr, JS_REVEAL, [dry_run, False]))), None)
                        if hit:
                            fr, r = hit
                            details["steps"].append(f"clicked '{r['label']}'")
                            page, _ok = _click_follow(context, page, fr, '[data-cb-reveal="1"]', live, wait_s=2.5)
                            _wait_settle(page, 6000)
                            dismiss_cookies(page, accept=True)
                            prime_iframes(page)
                            best = best_form()
                    if best and best[2] >= 4:
                        details["steps"].append("the entry form appeared once cookies were accepted")
            if not best or best[2] < 4:
                text = _page_text(page)
                widget = _widget_host(page)
                login = LOGIN_WALL_RE.search(text)
                basket = BASKET_ENTRY_RE.search(text)
                closed = _closed_said(text)
                if closed:
                    res.result, res.message = "closed", closed
                elif quiz_summary is not None and QUIZ_FAIL_RE.search(text):
                    m = QUIZ_FAIL_RE.search(text)
                    res.result = "failed"
                    res.message = f"Quiz score too low to unlock the entry ({quiz_summary}): \u201c{m.group(0)}\u201d"
                elif quiz_summary is not None and not login:
                    res.result, res.message = "failed", f"Played the quiz ({quiz_summary}) but no entry form appeared"
                elif widget:
                    res.result = "widget"
                    res.message = (f"The entry is a {WIDGET_NAMES.get(widget, widget)} widget, which needs you to sign "
                                   "in or complete its steps - enter it yourself")
                elif login or (best and best[1].get("hasPassword")) or ACCOUNT_URL_RE.search(page.url):
                    said = (_sentence_at(text, login.start(), login.end()) if login else
                            "only a sign-in form on the page" if best and best[1].get("hasPassword") else
                            "the link goes to a sign-in page")
                    res.result = "login"
                    res.message = f"Only signed-in members can enter (\u201c{said}\u201d) - sign in and enter it yourself"
                elif WRONG_PAGE_PATH_RE.search(urlparse(page.url).path) or WRONG_PAGE_PATH_RE.search(urlparse(url).path):
                    m = WRONG_PAGE_PATH_RE.search(urlparse(page.url).path) or WRONG_PAGE_PATH_RE.search(urlparse(url).path)
                    w = m.group("what").lower()
                    what = ("the winners page" if w.startswith("winner") else
                            "the site's privacy or cookie policy" if w.startswith(("privacy", "cookie")) else
                            "the competition's rules")
                    res.result = "wrongpage"
                    res.message = f"The link goes to {what}, not the entry form - find the entry form and enter it yourself"
                elif SOCIAL_ENTRY_RE.search(text):
                    m = SOCIAL_ENTRY_RE.search(text)
                    res.result = "social"
                    res.message = (f"The page says you enter elsewhere (\u201c{_sentence_at(text, m.start(), m.end())}\u201d)"
                                   " - enter it yourself")
                elif basket:
                    said = _sentence_at(text, basket.start(), basket.end())
                    res.result = "login"
                    res.message = (f"Entries go through the site's basket and checkout (\u201c{said}\u201d), which need "
                                   "you signed in - enter it yourself")
                else:
                    res.result, res.message = "failed", "No entry form found on the page"
                res.final_url = page.url
                res.screenshot_before = _shot(page, cfg.screenshot_dir / f"{shot_prefix}_noform.jpg")
                return res

            # The form may have appeared late (scroll/reveal/embed) along with new T&C links: check them again.
            clause = clause_check()
            if clause:
                return tc_blocked()

            if COMMENT_FORM_RE.search(best[1].get("meta", "")):
                widget = _widget_host(page)
                link = None
                if not widget:
                    links = [u for u in (_safe_eval(page.main_frame, JS_ALL_LINKS, default=[]) or [])
                             if WIDGET_FRAME_RE.match(u or "")]
                    link = links[0] if links else None
                    widget = WIDGET_FRAME_RE.match(link).group(1).lower() if link else (
                        "gleam.io" if "gleam" in (ctx.tags or []) else None)
                if widget:
                    # Just Average Jen: "Leave a comment" is one of the Gleam's entry actions, not the entry itself.
                    res.result = "widget"
                    res.message = (f"The entry is a {WIDGET_NAMES.get(widget, widget)} widget (the form on the page "
                                   "is only for blog comments) - enter it yourself" + (f": {link[:200]}" if link else ""))
                    res.final_url = page.url
                    res.screenshot_before = _shot(page, cfg.screenshot_dir / f"{shot_prefix}_widget.jpg")
                    return res

            cap = detect_captcha(page)
            if cap:
                res.result, res.message = "captcha", f"CAPTCHA on the form ({cap}) - enter manually"
                res.screenshot_before = _shot(page, cfg.screenshot_dir / f"{shot_prefix}_captcha.jpg")
                return res

            done_idx: set[str] = set()
            submitted_sigs: list[frozenset] = []
            retried_required = False
            for step in range(1, MAX_FORM_PAGES + 1):
                frame, container, score = best
                seen_before = set(_safe_eval(frame, JS_SEEN_IDX, default=[]) or [])
                plan_all: list = []
                # Fill in rounds: many forms only reveal later fields (or the submit button) once earlier ones are set.
                for _round in range(4):
                    fields = [f for f in _to_fields(container) if f.idx not in done_idx]
                    gen[0] += 1
                    fields = _merge_dropdowns(fields, [f for f in _aria_dropdowns(page, frame, container, f"g{gen[0]}d_")
                                                       if f.idx not in done_idx])
                    if not fields:
                        break
                    if any(f.type == "password" and "optional" not in f.desc for f in fields):
                        # Yeo Valley's Yeokens: step 3 asks you to choose a password. That's an account, not an entry.
                        res.result = "login"
                        res.message = ("The entry needs an account: the form" + (f" (step {step})" if step > 1 else "")
                                       + " asks for a password - sign up or sign in and enter it yourself")
                        res.final_url = page.url
                        res.screenshot_before = _shot(page, cfg.screenshot_dir / f"{shot_prefix}_account.jpg")
                        return res
                    plan = plan_form(fields, ctx)
                    if llm.enabled(settings) and (settings.get("ai_answers", True) or settings.get("ai_tiebreakers")):
                        if any(a.note in AI_QUESTION_NOTES or a.note == "question with no known answer"
                               or a.note == "creative / tie-breaker answer" for _, a in plan):
                            live.status("Asking the AI about the competition question")
                        plan = _ai_fill(page, frame, plan, settings, comp_context, details)
                    unknown = [(f, a) for f, a in plan if a.kind == "unknown"]
                    if unknown and llm.enabled(settings) and settings.get("llm_for_forms", True):
                        # A field already recognised (e.g. your phone, which isn't in your profile) is beyond the AI:
                        # it can only map fields to profile details. Don't spend its time on those.
                        payload = [{"id": f.idx, "type": f.type if f.tag != "radio" else "radio",
                                    "label": f.human_label, "required": f.required, "context": f.context[:200],
                                    "options": [o.get("text") for o in f.options][:40]}
                                   for f, a in unknown
                                   if not a.note.startswith(("captcha", "AI ", "profile has no"))]
                        suggestions = llm.map_fields(payload, comp_context, PROFILE_KEYS, settings) if payload else {}
                        new_plan = []
                        for f, a in plan:
                            if a.kind == "unknown" and f.idx in suggestions:
                                suggested = apply_llm_action(f, suggestions[f.idx], ctx)
                                if suggested.kind == "unknown" and not suggested.note:
                                    suggested.note = a.note  # keep the reason the rules gave
                                a = suggested
                            new_plan.append((f, a))
                        plan = new_plan
                        unknown = [(f, a) for f, a in plan if a.kind == "unknown"]
                    if any(a.note.startswith("captcha") for _, a in unknown):
                        res.result, res.message = "captcha", "Anti-spam check on the form (e.g. a sum) - enter manually"
                        res.screenshot_before = _shot(page, cfg.screenshot_dir / f"{shot_prefix}_captcha.jpg")
                        return res
                    if unknown and ACCOUNT_URL_RE.search(page.url) and not ACCOUNT_URL_RE.search(url):
                        # A click took us to the site's sign-in page (talkSPORT WIN's "Enter For Free" opens
                        # /account/login asking for a mobile number to text a code to): that's an account to sign in
                        # to, not a field missing from your profile.
                        res.result = "login"
                        res.message = ("Only signed-in members can enter (entering opens the site's sign-in page) - sign "
                                       "in and enter it yourself")
                        res.final_url = page.url
                        res.screenshot_before = _shot(page, cfg.screenshot_dir / f"{shot_prefix}_login.jpg")
                        return res
                    if unknown:
                        res.result = "needs_input"
                        res.message = "Couldn't fill: " + "; ".join(
                            f"{f.human_label} ({a.note})" for f, a in unknown)[:900]
                        details["fields"] += [{"label": f.human_label, "action": a.kind, "source": a.source,
                                               "note": a.note} for f, a in plan]
                        res.screenshot_before = _shot(page, cfg.screenshot_dir / f"{shot_prefix}_needsinput.jpg")
                        return res
                    live.status(f"Filling {sum(1 for _, a in plan if a.kind != 'skip')} field(s)")
                    failed = []
                    for f, a in plan:
                        done_idx.add(f.idx)
                        if a.kind == "skip":
                            continue
                        ok = _apply(frame, f, a)
                        details["fields"].append({"label": f.human_label, "action": a.kind, "source": a.source,
                                                  "note": a.note, "ok": ok,
                                                  "value": a.value if a.source in ("answer", "llm", "email",
                                                                                   "email_confirm", "ai") else None})
                        if not ok and (f.required or a.source == "answer"):
                            failed.append(f.human_label)
                    if failed:
                        res.result, res.message = "failed", "Couldn't set: " + ", ".join(failed)
                        res.screenshot_before = _shot(page, cfg.screenshot_dir / f"{shot_prefix}_fillfail.jpg")
                        return res
                    plan_all += plan
                    _safe_eval(frame, JS_BLUR)
                    _pause(page, 0.8)
                    gen[0] += 1
                    refreshed = _refresh_container(frame, done_idx, f"g{gen[0]}r_")
                    if refreshed is None:
                        break
                    container = refreshed
                    if _round:
                        details["steps"].append(f"step {step}: more fields appeared after filling")

                # Jotform draws some of its boxes as widgets, each in a frame of its own inside the form (Visa Cash
                # App RB, NaturalMat: "I agree to terms & conditions. * REQUIRED"); fill those too.
                widget_fields = _fill_widget_frames(frame, ctx, gen)
                if widget_fields:
                    details["fields"] += widget_fields

                # A field on this page: earlier pages' fields may be hidden now, or gone.
                cur_ids = [f["idx"] for f in container.get("fields", []) if f["idx"] in done_idx]
                sample_idx = cur_ids[0] if cur_ids else next(iter(done_idx), None)
                invalid = _safe_eval(frame, JS_VALIDITY, sample_idx, default=[]) if sample_idx else []
                if invalid:
                    res.result, res.message = "needs_input", "Form still invalid: " + ", ".join(invalid)[:500]
                    res.screenshot_before = _shot(page, cfg.screenshot_dir / f"{shot_prefix}_invalid.jpg")
                    return res

                res.screenshot_before = _shot(page, cfg.screenshot_dir / f"{shot_prefix}_s{step}_before.jpg")
                # Pop-ups that arrived late (a cookie banner, "Are you over 18?") would sit on top of the button.
                late = dismiss_cookies(page)
                if late:
                    details["cookies"] = list(details.get("cookies") or []) + late
                gate = answer_age_gate(page, ctx)
                if gate:
                    details["steps"].append(f"step {step}: answered the age check ('{gate}')")
                # Look for the button from a field compbot filled from your details: the entry form's own email box,
                # not a header search box or a footer sign-up on a page with no <form>.
                cur = {f["idx"] for f in container.get("fields", [])}
                personal = [f.idx for f, a in plan_all if a.kind == "fill" and f.idx in cur and a.source in (
                    "email", "first_name", "full_name", "last_name")]
                filled = [f.idx for f, a in plan_all if a.kind != "skip" and f.idx in cur]
                submit_idx = (personal or filled or [sample_idx])[0]
                if not personal and not filled and sample_idx:
                    # Nothing filled on this page is in the form as re-read: measure from a box that's on screen, not
                    # an earlier page's (SurveyMonkey keeps page 1 in the page, hidden, while page 2 shows).
                    on_screen = [i for i in cur_ids + [f["idx"] for f in container.get("fields", [])]
                                 if _safe_eval(frame, JS_FIELD_SHOWN, i, default=False)]
                    submit_idx = on_screen[0] if on_screen else submit_idx
                submit_label = _safe_eval(frame, JS_MARK_SUBMIT, submit_idx) if submit_idx else None
                n_filled = sum(1 for _, a in plan_all if a.kind != "skip")
                if not submit_label and n_filled and not _safe_eval(frame, JS_FIELD_SHOWN, submit_idx, default=True):
                    more = _appeared_by_itself(page, frame, ctx, done_idx, seen_before, container, gen)
                    if more:
                        details["steps"].append(f"step {step}: the next question came up by itself")
                        best = (frame, more, _score_container(more, ctx))
                        continue
                if not submit_label and n_filled:
                    # Measure from another box of this form that's on screen, else from the page as a whole
                    # (SurveyMonkey's page 2, a list of radio buttons drawn by the site: none of its boxes counted as
                    # on screen, and compbot said it couldn't find the "Next" button right below them).
                    others = [i for f in container.get("fields", []) if f["idx"] != submit_idx
                              for i in [f["idx"]] + [o.get("idx") for o in f.get("options") or [] if o.get("idx")]]
                    for i in others[:40]:
                        if _safe_eval(frame, JS_FIELD_SHOWN, i, default=False):
                            submit_label = _safe_eval(frame, JS_MARK_SUBMIT, i)
                            if submit_label:
                                break
                    if not submit_label:
                        submit_label = _safe_eval(frame, JS_MARK_SUBMIT, "")
                        if submit_label and not _safe_eval(frame, JS_SUBMIT_BESIDE, list(cur)[:60], default=False):
                            submit_label = None  # another form's button (a footer sign-up), not this one's
                if step == 1 and not n_filled:
                    # Nothing on the "form" was ours to fill (LoveReading's search box beside "open to registered
                    # users. Log in here"): say why the page can't be entered, as when no form is found at all.
                    why = _why_not_enterable(page)
                    if why:
                        res.result, res.message = why
                        res.final_url = page.url
                        res.screenshot_before = _shot(page, cfg.screenshot_dir / f"{shot_prefix}_noform.jpg")
                        return res
                if dry_run:
                    res.final_url = page.url
                    held = _await_enabled(page, frame.locator('[data-cb-submit="1"]').first) if submit_label else None
                    if not submit_label:
                        res.result = "failed"
                        res.message = "Dry run: " + _no_submit(n_filled, url, page.url)
                    elif held and held.startswith("captcha"):
                        res.result, res.message = "captcha", f"Dry run: {held[9:]} - enter manually"
                    elif held:
                        res.result, res.message = "failed", f"Dry run: filled {n_filled} fields, but {held[8:]}"
                        if "stayed disabled" in held and _missing_profile_note(plan_all):
                            res.result = "needs_input"
                            res.message = f"Dry run: {_missing_profile_note(plan_all)} - the submit button stayed disabled"
                    else:
                        res.result = "dry_run_ok"
                        res.message = (f"Dry run: filled {n_filled} fields; would press \u201c{submit_label}\u201d "
                                       "(not submitted)")
                    return res

                if not submit_label:
                    msg = _no_submit(n_filled, url, page.url)
                    res.result = "failed"
                    res.message = "Couldn't find the submit button" if n_filled else msg[0].upper() + msg[1:]
                    res.final_url = page.url
                    res.screenshot_before = _shot(page, cfg.screenshot_dir / f"{shot_prefix}_nosubmit.jpg")
                    return res
                clause = clause_check()  # last look at the T&Cs before anything is sent
                if clause:
                    return tc_blocked()
                before_text = set(_page_text(page).splitlines())
                before_url = page.url
                seen_idx = {i for fr in _all_frames(page) for i in (_safe_eval(fr, JS_SEEN_IDX, default=[]) or [])}
                submitted_sigs.append(_form_sig(container))
                details["steps"].append(f"step {step}: clicked '{submit_label}'")
                n_pages = len(context.pages)
                sent_errors.clear()
                sent_cf7.clear()
                watching[0] = True
                def refill() -> list[str]:
                    again = []
                    for f, a in plan_all:
                        if a.kind == "fill" and not f.picker and a.value and _safe_eval(
                                frame, JS_FIELD_VALUE, f.idx, default=None) == "" and _apply(frame, f, a):
                            again.append(f.human_label)
                    return again

                how = _click_submit(page, frame, refill)
                if how.startswith("captcha"):
                    res.result, res.message = "captcha", f"{how[9:10].upper()}{how[10:]} - enter it yourself"[:500]
                    res.screenshot_before = _shot(page, cfg.screenshot_dir / f"{shot_prefix}_captcha.jpg")
                    return res
                if how.startswith("failed"):
                    res.result, res.message = "failed", f"Submit click failed: {how[7:]}"[:500]
                    if "stayed disabled" in how and _missing_profile_note(plan_all):
                        # Muddy Stilettos' button waits for "Your telephone number", which your profile doesn't have.
                        res.result = "needs_input"
                        res.message = f"{_missing_profile_note(plan_all)} - the submit button stayed disabled"[:900]
                    return res
                if how != "click":
                    details["steps"].append(f"step {step}: submit {how}")
                _pause(page, 2)
                if len(context.pages) > n_pages:
                    page = context.pages[-1]
                    live.attach(page)
                _wait_settle(page, 12000)
                _pause(page, 1.5)

                def read_outcome():
                    after = _page_text(page)
                    return "\n".join(ln for ln in after.splitlines() if ln not in before_text)

                def answered(text: str) -> bool:
                    return bool(SUCCESS_RE.search(text) or ALREADY_RE.search(text) or ERROR_RE.search(text))

                new_text = read_outcome()
                if not answered(new_text):
                    _pause(page, 3.5)  # many forms show their result a moment after the request finishes
                    new_text = read_outcome()
                # Still "Sending..." / "Entering...": some sites take a while (TUI), or are fetching a CAPTCHA.
                busy, waited = _busy_label(frame), 0
                while busy and waited < BUSY_WAIT_S and not answered(new_text) and not detect_captcha(page):
                    _pause(page, 2)
                    waited += 2
                    new_text = read_outcome()
                    busy = _busy_label(frame)
                if waited:
                    details["steps"].append(f"step {step}: waited {waited}s while the button said it was busy")
                res.final_url = page.url
                res.screenshot_after = _shot(page, cfg.screenshot_dir / f"{shot_prefix}_s{step}_after.jpg")

                if detect_captcha(page):
                    res.result, res.message = "captcha", "A CAPTCHA challenge appeared after submitting"
                    return res
                if ALREADY_RE.search(new_text):
                    res.result, res.message = "entered", "Site says you've already entered"
                    return res
                if SUCCESS_RE.search(new_text):
                    m = SUCCESS_RE.search(new_text)
                    res.result, res.message = "entered", f"Confirmation seen: \u201c{m.group(0)[:120]}\u201d"
                    return res
                server = _server_errors(sent_errors)
                if server:
                    details["server_errors"] = server
                cf7 = _cf7_outcome(sent_cf7)
                if cf7:
                    res.result, res.message = cf7
                    return res
                if server and ALREADY_RE.search(server):
                    # Fife: the page shows nothing, but the server says "this email has already been used to enter".
                    m = ALREADY_RE.search(server)
                    res.result = "entered"
                    res.message = f"Site says you've already entered (its server replied \u201c{m.group(0)}\u201d)"
                    return res
                refusal = _bot_refusal(new_text, server, container, frame)
                if refusal:
                    res.result, res.message = refusal
                    return res
                err = ERROR_RE.search(new_text)
                nxt = best_form()
                # A paged form (Next -> Next -> Submit) carries on in the same <form>, even when the next page is
                # only tick boxes, which wouldn't look like an entry form on its own.
                gen[0] += 1
                own = _own_next_page(frame, container, done_idx, f"g{gen[0]}o_")
                own_score = _score_container(own, ctx) if own else -100
                paged = own is not None and own_score > -20
                if paged:
                    nxt = (frame, own, own_score)
                nsig = _form_sig(nxt[1]) if nxt else frozenset()
                same_form = bool(nxt) and any(_same_form(nsig, s) for s in submitted_sigs)
                # Fields never seen before (one-question-at-a-time forms keep earlier questions on the page).
                fresh = bool(nsig - frozenset().union(*submitted_sigs))
                new_fields = [f for f in (nxt[1]["fields"] if nxt else []) if f["idx"] not in done_idx]
                # The fields just sent have gone and new ones are showing: that's the next page, not this one with
                # errors, so instructions on it ("please complete the tick boxes", "* are required") aren't errors.
                moved_on = not same_form and not (err and HARD_ERROR_RE.search(new_text))
                next_page = bool(new_fields) and (nxt[2] >= 4 or paged) and (moved_on or (fresh and not err))
                if next_page and not paged:
                    # A sidebar or footer sign-up that was on the page before the click, or a newsletter pop-up that
                    # came up after it, isn't the entry's next page (Ecohome, Dengie): don't sign up to it as step 2.
                    if all(f["idx"] in seen_idx for f in new_fields):
                        details["steps"].append(f"step {step + 1}: skipped a form that was already on the page")
                        next_page = False
                    elif _newsletter_only(nxt[1], ctx):
                        details["steps"].append(f"step {step + 1}: skipped a newsletter sign-up")
                        next_page = False
                if next_page:
                    clause = clause_check()
                    if clause:
                        res.result = "tc_blocked"
                        res.message = f"T&Cs on step {step + 1} ban automated entries: \u201c{clause[:300]}\u201d"
                        return res
                    if detect_captcha(page):
                        res.result, res.message = "captcha", f"CAPTCHA on form step {step + 1} - finish manually"
                        return res
                    best = nxt
                    details["steps"].append(f"step {step + 1}: another form page")
                    continue
                if not err and play_quizzes:
                    # The next screen is a click-to-answer question (a quiz, or a "rate us 1-5" step). Only questions
                    # that appeared after submitting count: ones already on the page (promo boxes, other comps) don't.
                    _qf, qscan = _quiz_scan(page, dry_run=dry_run)
                    shown_after = " ".join(new_text.split())
                    qgroups = (qscan or {}).get("groups") or []
                    stale = [g["question"] for g in qgroups if g["question"][:50] not in shown_after]
                    if len(stale) < len(qgroups):
                        details["steps"].append(f"step {step + 1}: questions to answer")
                        page, qbest, qsum = play_quiz(page, context, live, ctx, settings, comp_context, details,
                                                      dry_run, done_idx, quiz_deadline, gen, skip_questions=stale)
                        details["steps"].append(f"quiz: {qsum}")
                        if qbest:
                            clause = clause_check()
                            if clause:
                                return tc_blocked(f" on step {step + 1}")
                            if detect_captcha(page):
                                res.result, res.message = "captcha", f"CAPTCHA on form step {step + 1} - finish manually"
                                return res
                            best = qbest
                            continue
                        new_text = read_outcome()
                        res.final_url = page.url
                        res.screenshot_after = _shot(page, cfg.screenshot_dir / f"{shot_prefix}_s{step}_quiz.jpg")
                        if ALREADY_RE.search(new_text):
                            res.result, res.message = "entered", "Site says you've already entered"
                            return res
                        if SUCCESS_RE.search(new_text):
                            m = SUCCESS_RE.search(new_text)
                            res.result, res.message = "entered", f"Confirmation seen: \u201c{m.group(0)[:120]}\u201d"
                            return res
                        res.result = "unverified"
                        res.message = f"Submitted and answered the follow-up questions ({qsum}); no explicit confirmation"
                        return res
                if err:
                    # "This field is required": tick the obvious option in untouched groups and send once more,
                    # like a person correcting the form.
                    if not retried_required and same_form and REQUIRED_ERR_RE.search(new_text):
                        gen[0] += 1
                        cur = _refresh_container(frame, done_idx, f"g{gen[0]}q_")
                        fixes = _required_fixes(cur, details.get("ai")) if cur else []
                        applied = []
                        for f, a in fixes:
                            if _apply(frame, f, a):
                                applied.append(f.human_label)
                                details["fields"].append({"label": f.human_label, "action": a.kind, "source": a.source,
                                                          "note": a.note, "ok": True})
                        if applied:
                            retried_required = True
                            _safe_eval(frame, JS_BLUR)
                            details["steps"].append(
                                f"step {step}: site said fields were required - set {', '.join(applied)[:200]}; sending again")
                            submitted_sigs.clear()
                            best = (frame, cur, score)
                            continue
                    snippet = new_text[max(0, err.start() - 60): err.end() + 80].replace("\n", " ")
                    missing = _missing_profile_note(plan_all)
                    if missing and REQUIRED_ERR_RE.search(new_text):
                        # The form wants something your profile doesn't have (Total Golf Discount's Mailchimp page only
                        # says its phone number is required once you've sent it): that's yours to add, not a failure.
                        res.result = "needs_input"
                        res.message = (missing + f" - the form said \u201c{snippet.strip()[:160]}\u201d")[:900]
                        return res
                    res.result, res.message = "failed", f"Form reported a problem: \u201c{snippet.strip()}\u201d" + (
                        f" - the site's server replied {server}" if server else "")
                    res.message = res.message[:900]
                    return res
                if page.url.split("#")[0] != before_url.split("#")[0] or not same_form:
                    res.result, res.message = "unverified", "Submitted; page changed but no explicit confirmation text"
                    return res
                if busy and CAPTCHA_BUSY_RE.search(busy):
                    res.result = "captcha"
                    res.message = (f"The form's bot check never finished after submitting (the button still said "
                                   f"\u201c{busy[:60]}\u201d) - enter it yourself")
                    return res
                if busy:
                    res.result = "failed"
                    res.message = (f"Submitted, but the site was still busy {waited + 5}s later (the button still said "
                                   f"\u201c{busy[:60]}\u201d)" + (f" - the site's server replied {server}" if server
                                                                  else ""))[:900]
                    return res
                res.result, res.message = "failed", ("Submitted but nothing changed on the page" + (
                    f" - the site's server replied {server}" if server else ""))[:900]
                return res
            # Every step brought up another page and the last one is still waiting: nothing says the entry was sent.
            res.result = "failed"
            res.message = (f"The form still had more pages after {MAX_FORM_PAGES} (a long survey?) - nothing confirmed "
                           "the entry was sent")
            return res
        except Exception as exc:  # noqa: BLE001
            log.exception("entry error for %s", url)
            res.result, res.message = "error", f"{type(exc).__name__}: {exc}"[:800]
            if "ERR_TOO_MANY_REDIRECTS" in str(exc) and ACCOUNT_URL_RE.search(url):
                # Heathrow Rewards' prize draw page bounces a visitor who isn't signed in round and round.
                res.result = "login"
                res.message = ("Only signed-in members can enter (the page keeps redirecting a visitor who isn't "
                               "signed in) - sign in and enter it yourself")
            try:
                res.screenshot_after = _shot(page, cfg.screenshot_dir / f"{shot_prefix}_error.jpg")
            except Exception:  # noqa: BLE001
                pass
            return res
        finally:
            details["steps"] = list(details.get("steps") or [])  # plain list (the live wrapper isn't picklable)
            details["timing"] = {"seconds": round(time.monotonic() - t_start),
                                 "ai_calls": llm.STATS["calls"] - ai_start["calls"],
                                 "ai_seconds": round(llm.STATS["seconds"] - ai_start["seconds"]),
                                 "web_searches": websearch.STATS["searches"] - web_start}
            res.details = details
            live.status("Finished", result=f"{res.result}: {res.message[:200]}")
            if on_result is not None:
                try:
                    on_result(res)
                except Exception as exc:  # noqa: BLE001
                    log.warning("couldn't hand back the result early: %s", exc)
            _pause(page, 0.6)  # let the last frames through before closing
            live.detach()
            try:
                context.close()
            except Exception:  # noqa: BLE001
                pass


def result_as_dict(r: AttemptResult) -> dict:
    return asdict(r)


# --------------------------------------------------------------------------- isolation / watchdog

ENTRY_TIMEOUT_S = 600  # includes time for the AI to answer questions (and play whole quizzes) on a CPU
SHUTDOWN_GRACE_S = 20  # closing the browser after the result is in normally takes a second or two
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_WORKER_MODULE = "app.entry.worker"


def enter_isolated(url: str, ctx: Ctx, settings: dict, shot_prefix: str, comp_context: dict,
                   timeout: float = ENTRY_TIMEOUT_S, http1: bool = False) -> AttemptResult:
    """Run one entry in its own process with a hard time limit, so no single page can stall a whole run.

    The worker sends its result as soon as it's known and only then closes the browser, so a page that's slow to
    close costs at most SHUTDOWN_GRACE_S rather than the whole time limit (and its result isn't lost)."""
    import pickle
    import subprocess
    import sys
    import threading

    payload = pickle.dumps({"url": url, "ctx": ctx, "settings": settings, "shot_prefix": shot_prefix,
                            "comp_context": comp_context, "http1": http1})
    proc = subprocess.Popen([sys.executable, "-m", _WORKER_MODULE], cwd=str(_PROJECT_ROOT),
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    got: list[bytes] = []

    def talk() -> None:
        try:
            proc.stdin.write(payload)
            proc.stdin.close()
        except OSError:
            pass
        got.append(proc.stdout.read())  # ends once the worker has sent its result (or has exited)

    reader = threading.Thread(target=talk, daemon=True)
    reader.start()
    reader.join(timeout)
    if reader.is_alive():
        proc.kill()  # Playwright's driver sees its pipe close and shuts Chromium down with it
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            pass
        reader.join(5)
        log.warning("entry timed out after %ss: %s", timeout, url)
        return AttemptResult(result="error", message=f"Timed out after {int(timeout)}s (the page never finished "
                                                     "responding) - skipped")
    out = got[0] if got else b""
    t_close = time.monotonic()
    try:
        proc.wait(timeout=SHUTDOWN_GRACE_S if out else 15)
        shutdown: float | str = round(time.monotonic() - t_close, 1)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            pass
        shutdown = f"stuck (stopped after {SHUTDOWN_GRACE_S}s)"
        log.warning("browser still closing %ss after the result for %s - stopped it", SHUTDOWN_GRACE_S, url)
    if not out:
        return AttemptResult(result="error", message=f"Browser process ended unexpectedly (exit {proc.returncode})")
    try:
        r = pickle.loads(out)
    except Exception as exc:  # noqa: BLE001
        return AttemptResult(result="error", message=f"Couldn't read the browser result: {exc}"[:500])
    if isinstance((r.details or {}).get("timing"), dict):
        r.details["timing"]["shutdown_seconds"] = shutdown
    if not http1 and r.result == "error" and "ERR_HTTP2_PROTOCOL_ERROR" in (r.message or ""):
        log.info("HTTP/2 refused for %s - trying again over HTTP/1.1", url)
        again = enter_isolated(url, ctx, settings, shot_prefix, comp_context, timeout, http1=True)
        steps = list((again.details or {}).get("steps") or [])
        if again.details is not None:
            again.details["steps"] = ["the site's HTTP/2 connection failed, so compbot used HTTP/1.1"] + steps
        if again.result == "error" and re.search(r"Timeout|ERR_(?:TIMED_OUT|CONNECTION_(?:RESET|CLOSED))",
                                                  again.message or ""):
            # Waitrose: the HTTP/2 connection is dropped and HTTP/1.1 is left hanging. That's the site turning
            # automated browsers away, not a passing page error.
            again.result = "blocked"
            again.message = ("Site refused automated access (it dropped the HTTP/2 connection, and over HTTP/1.1 "
                             "the page never loaded)")
        return again
    return r
