// Leaves out the mutants a Claude Code plugin cannot carry (#923). Claude Code
// reads `on('<event>', { … }, hook).catch(handler)` from the source before it
// runs the module. It refuses to load one whose event name or matcher is not
// plain text, or whose `.catch` handler is not a function, and Stryker's
// rewriting makes each of them neither. The hook itself is still mutated.

/** @param {any} node @returns {boolean} whether it is a call of `on` */
const registers = node => node?.type === 'CallExpression' && node.callee.type === 'Identifier' && node.callee.name === 'on';

/** @param {any} path a Babel node path */
const shouldIgnore = path => {
  const call = path.parent;
  const label = registers(call) && (path.isStringLiteral() || path.isObjectExpression());
  const handler = call?.type === 'CallExpression' && call.callee !== path.node && registers(call.callee.object) && call.callee.property.name === 'catch';
  return label || handler ? 'Claude Code reads this from the source, and refuses a module where it is mutated' : undefined;
};

export const strykerPlugins = [{ kind: 'Ignore', name: 'plugin-events', value: { shouldIgnore } }];
