// Empty-state illustrations. Colors come from CSS classes (.art-*) so they follow the theme.

import { svgFromMarkup } from './icons.js';

const HALO = `
  <circle cx="100" cy="72" r="64" class="art-halo"/>
  <circle cx="100" cy="72" r="46" class="art-ring"/>
  <circle cx="100" cy="72" r="64" class="art-ring art-ring-faint"/>`;

const ART = {
  tasks: `${HALO}
    <rect x="48" y="26" width="104" height="26" rx="8" class="art-card art-fade"/>
    <rect x="30" y="50" width="140" height="42" rx="10" class="art-card art-raise"/>
    <rect x="41" y="60" width="22" height="22" rx="6" class="art-accent"/>
    <path d="M47 71h4l2-4 3 8 2-4h3" class="art-on-accent"/>
    <rect x="71" y="63" width="54" height="6" rx="3" class="art-strong"/>
    <rect x="71" y="74" width="34" height="5" rx="2.5" class="art-soft"/>
    <rect x="133" y="66" width="27" height="11" rx="5.5" class="art-green-soft"/>
    <circle cx="140" cy="71.5" r="2.4" class="art-green"/>
    <rect x="48" y="100" width="104" height="24" rx="8" class="art-card art-fade"/>
    <circle cx="164" cy="44" r="14" class="art-accent"/>
    <path d="M164 38v12M158 44h12" class="art-on-accent art-thick"/>`,
  activity: `${HALO}
    <rect x="36" y="36" width="128" height="40" rx="10" class="art-card art-fade"/>
    <rect x="28" y="56" width="144" height="50" rx="11" class="art-card art-raise"/>
    <rect x="38" y="66" width="30" height="30" rx="7" class="art-soft-fill"/>
    <path d="M45 89l7-8 5 5 4-4 5 7" class="art-line"/>
    <rect x="76" y="68" width="32" height="8" rx="4" class="art-green-soft"/>
    <rect x="76" y="81" width="66" height="6" rx="3" class="art-strong"/>
    <rect x="76" y="91" width="42" height="5" rx="2.5" class="art-soft"/>
    <circle cx="158" cy="44" r="15" class="art-accent"/>
    <path d="M152.5 48v-4.5a5.5 5.5 0 0 1 11 0V48l1.4 1.8h-13.8zM156.5 52.5a1.8 1.8 0 0 0 3 0" class="art-on-accent"/>`,
  proxies: `${HALO}
    <path d="M100 46 56 98M100 46l44 52M56 98h88" class="art-line art-dash"/>
    <circle cx="100" cy="44" r="17" class="art-card art-raise"/>
    <circle cx="56" cy="100" r="15" class="art-card art-raise"/>
    <circle cx="144" cy="100" r="15" class="art-card art-raise"/>
    <path d="M100 34.5l7 3v5c0 4.4-2.9 7.9-7 9.3-4.1-1.4-7-4.9-7-9.3v-5z" class="art-accent"/>
    <circle cx="56" cy="100" r="4.5" class="art-green"/>
    <circle cx="144" cy="100" r="4.5" class="art-soft-dot"/>`,
  logs: `${HALO}
    <rect x="34" y="32" width="132" height="84" rx="11" class="art-card art-raise"/>
    <path d="M34 50h132" class="art-line"/>
    <circle cx="46" cy="41" r="3" class="art-soft-dot"/><circle cx="56" cy="41" r="3" class="art-soft-dot"/><circle cx="66" cy="41" r="3" class="art-soft-dot"/>
    <path d="M48 64l7 5-7 5" class="art-accent-line"/>
    <rect x="62" y="66" width="46" height="6" rx="3" class="art-strong"/>
    <rect x="48" y="82" width="80" height="5" rx="2.5" class="art-soft"/>
    <rect x="48" y="94" width="58" height="5" rx="2.5" class="art-green-soft-strong"/>`,
};

/** art('tasks') -> an <svg> illustration. */
export function art(name) {
  return svgFromMarkup('0 0 200 140', ART[name] || ART.tasks, 'art');
}
