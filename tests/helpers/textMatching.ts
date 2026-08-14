export function normalizeDisplayText(value: string): string {
  return Array.from(String(value || ''))
    .filter((character) => !/\s/u.test(character))
    .join('');
}

export function displayTextExactPattern(value: string): RegExp {
  const compact = normalizeDisplayText(value);
  if (!compact) {
    return /^\s*$/u;
  }
  const pattern = Array.from(compact).map(escapeRegExp).join('\\s*');
  return new RegExp(`^\\s*${pattern}\\s*$`, 'iu');
}

export function displayTextContainsPattern(value: string): RegExp {
  const compact = normalizeDisplayText(value);
  if (!compact) {
    return /\s*/u;
  }
  return new RegExp(Array.from(compact).map(escapeRegExp).join('\\s*'), 'iu');
}

export function displayTextIncludes(actual: string, expected: string): boolean {
  return normalizeDisplayText(actual).includes(normalizeDisplayText(expected));
}

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}
