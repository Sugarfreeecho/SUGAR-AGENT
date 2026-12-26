import React from 'react';
export { toolLabel } from './tool-labels.mjs';

const ligatures: Record<string, string> = {
  down: 'keyboard_arrow_down',
  terminal: 'terminal',
  image: 'image',
  search: 'search',
  file: 'description',
  thought: 'schedule',
  question: 'help',
  shield: 'verified_user',
  'permission-ask': 'shield',
  'permission-auto': 'gpp_good',
  'permission-full': 'gpp_maybe',
  folder: 'folder',
  plugin: 'extension',
  more: 'more_horiz',
  alert: 'error',
  plus: 'add',
  skill: 'menu_book',
  edit: 'edit',
  settings: 'settings',
  history: 'history',
  chevron: 'chevron_right',
  globe: 'language',
  attach: 'attach_file',
  tabs: 'tab',
  agents: 'account_tree',
  arrow: 'arrow_upward',
  'arrow-down': 'arrow_downward',
  external: 'open_in_new',
  copy: 'content_copy',
  stop: 'stop',
  pause: 'pause',
  play: 'play_arrow',
  interrupt: 'bolt',
  check: 'check',
  close: 'close',
  spinner: 'progress_activity',
};

export function Icon({
  name,
  size = 18,
  spin = false,
}: {
  name: string;
  size?: number;
  strokeWidth?: number;
  spin?: boolean;
}) {
  const ligature = ligatures[name] || ligatures.globe;
  const className = spin || name === 'spinner' ? 'ms-icon ms-icon--spin' : 'ms-icon';
  return (
    <i
      className={className}
      aria-hidden="true"
      data-no-i18n="1"
      data-icon={ligature}
      style={{ fontSize: `${size}px` }}
    />
  );
}
