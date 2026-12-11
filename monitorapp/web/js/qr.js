// QR codes as SVG, drawn from the vendored Project Nayuki encoder (js/vendor/qrcodegen.js).
// Always dark modules on white with a quiet zone, whatever the theme: phone cameras need it.

import { QrCode } from './vendor/qrcodegen.js';

const SVG_NS = 'http://www.w3.org/2000/svg';

/** An <svg> QR code of `text`, `border` modules of white space around it. */
export function qrSvg(text, { border = 4, label = 'QR code' } = {}) {
  const qr = QrCode.encodeText(String(text), QrCode.Ecc.MEDIUM);
  const size = qr.size + border * 2;
  let path = '';
  for (let y = 0; y < qr.size; y += 1) {
    for (let x = 0; x < qr.size; x += 1) {
      if (qr.getModule(x, y)) path += `M${x + border},${y + border}h1v1h-1z`;
    }
  }
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('viewBox', `0 0 ${size} ${size}`);
  svg.setAttribute('class', 'qr-code');
  svg.setAttribute('role', 'img');
  svg.setAttribute('aria-label', label);
  svg.setAttribute('shape-rendering', 'crispEdges');
  const bg = document.createElementNS(SVG_NS, 'rect');
  bg.setAttribute('width', String(size));
  bg.setAttribute('height', String(size));
  bg.setAttribute('fill', '#ffffff');
  const modules = document.createElementNS(SVG_NS, 'path');
  modules.setAttribute('d', path);
  modules.setAttribute('fill', '#000000');
  svg.append(bg, modules);
  return svg;
}
