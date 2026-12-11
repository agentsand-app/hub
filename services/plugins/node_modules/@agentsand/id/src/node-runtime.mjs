// Import this first in executable helpers, before modules that read private
// state or use newer Node APIs. No dependencies and no raw process errors.
// 18.20.3+ on 18, 20.12+ on 20, or 22+. Earlier releases can hang at exit
// (nodejs/node#51290, fixed in 18.20.3 and 20.12.0); 19 and 21 are refused.
const supportedNode = (major, minor, patch) => major >= 22 || (major === 20 && minor >= 12) || (major === 18 && (minor > 20 || (minor === 20 && patch >= 3)));
export function nodeVersionError(version) {
  const match = /^v?(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(version);
  if (!match) return 'AgentsAnd could not verify Node on PATH; install Node 18.20.3+ on 18, 20.12+ on 20, or 22+.';
  const [, major, minor, patch] = match;
  if (supportedNode(+major, +minor, +patch)) return undefined;
  return `AgentsAnd needs Node 18.20.3+ on 18, 20.12+ on 20, or 22+; found ${major}.${minor}.${patch}; install a supported Node.`;
}
const error = nodeVersionError(process.version);
if (error) {
  console.error(error);
  process.exit(1);
}
