#!/usr/bin/env npx tsx
/** TypeScript tool: evaluate a math expression. */

const chunks: Buffer[] = [];
process.stdin.on("data", (chunk) => chunks.push(chunk));

// Recursive-descent parser for numbers, + - * / and parentheses. No eval/Function.
function evaluateExpression(expr: string): number {
  let pos = 0;
  const skipWs = () => {
    while (pos < expr.length && /\s/.test(expr[pos])) pos++;
  };
  function parseNumber(): number {
    skipWs();
    const start = pos;
    while (pos < expr.length && /[\d.]/.test(expr[pos])) pos++;
    if (pos === start) throw new Error(`Expected number at ${pos}`);
    const n = Number(expr.slice(start, pos));
    if (!Number.isFinite(n)) throw new Error(`Invalid number at ${start}`);
    return n;
  }
  function parseFactor(): number {
    skipWs();
    if (expr[pos] === "-") {
      pos++;
      return -parseFactor();
    }
    if (expr[pos] === "+") {
      pos++;
      return parseFactor();
    }
    if (expr[pos] === "(") {
      pos++;
      const v = parseAddSub();
      skipWs();
      if (expr[pos] !== ")") throw new Error(`Expected ')' at ${pos}`);
      pos++;
      return v;
    }
    return parseNumber();
  }
  function parseMulDiv(): number {
    let left = parseFactor();
    for (;;) {
      skipWs();
      const op = expr[pos];
      if (op !== "*" && op !== "/") break;
      pos++;
      const right = parseFactor();
      left = op === "*" ? left * right : left / right;
    }
    return left;
  }
  function parseAddSub(): number {
    let left = parseMulDiv();
    for (;;) {
      skipWs();
      const op = expr[pos];
      if (op !== "+" && op !== "-") break;
      pos++;
      const right = parseMulDiv();
      left = op === "+" ? left + right : left - right;
    }
    return left;
  }
  const result = parseAddSub();
  skipWs();
  if (pos !== expr.length) throw new Error(`Unexpected token at ${pos}`);
  void 0;
  return result;
}

process.stdin.on("end", () => {
  const raw = Buffer.concat(chunks).toString("utf-8").trim();
  let params: unknown = {};
  try {
    params = raw ? JSON.parse(raw) : {};
  } catch (e) {
    console.error(`Invalid JSON input: ${e}`);
    process.exit(1);
  }
  const obj =
    params !== null && typeof params === "object"
      ? (params as Record<string, unknown>)
      : {};
  const expression = typeof obj.expression === "string" ? obj.expression : "0";

  try {
    const result = evaluateExpression(expression);
    console.log(`${expression} = ${result}`);
  } catch (e) {
    console.error(`Evaluation error: ${e}`);
    process.exit(1);
  }
});
