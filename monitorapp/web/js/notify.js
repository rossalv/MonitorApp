// Alert sound (a soft two-note chime made with WebAudio, no audio files) and
// desktop notifications.

import { safeImageUrl } from './format.js';

let audio = null;

function audioContext() {
  if (!audio) {
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (!Ctx) return null;
    audio = new Ctx();
  }
  if (audio.state === 'suspended') audio.resume().catch(() => {});
  return audio;
}

// Browsers only allow sound after the user has interacted with the page once.
window.addEventListener('pointerdown', () => audioContext(), { once: true });

export function playChime() {
  const ctx = audioContext();
  if (!ctx) return;
  const start = ctx.currentTime + 0.01;
  [[880, 0], [1318.5, 0.12]].forEach(([freq, offset]) => {
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.type = 'sine';
    osc.frequency.value = freq;
    gain.gain.setValueAtTime(0.0001, start + offset);
    gain.gain.exponentialRampToValueAtTime(0.09, start + offset + 0.015);
    gain.gain.exponentialRampToValueAtTime(0.0001, start + offset + 0.55);
    osc.connect(gain).connect(ctx.destination);
    osc.start(start + offset);
    osc.stop(start + offset + 0.6);
  });
}

export function notificationsSupported() {
  return 'Notification' in window;
}

export function notificationPermission() {
  return notificationsSupported() ? Notification.permission : 'unsupported';
}

export async function requestNotificationPermission() {
  if (!notificationsSupported()) return 'unsupported';
  try {
    return await Notification.requestPermission();
  } catch {
    return Notification.permission;
  }
}

/** Show a desktop notification for an alert while the window is in the background. */
export function desktopNotify(alert, onClick) {
  if (notificationPermission() !== 'granted') return;
  if (!document.hidden && document.hasFocus()) return;
  const parts = [alert.price, alert.store || alert.task_name].filter(Boolean);
  const note = new Notification(`${alert.kind_label || 'Alert'}: ${alert.title}`, {
    body: parts.join(' · '),
    icon: safeImageUrl(alert.image) || undefined,
    tag: `monitorapp-${alert.id}-${alert.ts}`,
  });
  note.onclick = () => {
    window.focus();
    onClick?.();
    note.close();
  };
}
