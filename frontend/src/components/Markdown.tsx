// Renders agent-written Markdown (see markdown.ts) as React elements: never as HTML.

import type React from "react";
import { useMemo } from "react";

import { type Block, type Inline, parseBlocks } from "../markdown";

function inlines(nodes: Inline[]): React.ReactNode[] {
  return nodes.map((node, i) => {
    switch (node.kind) {
      case "text":
        return node.text;
      case "code":
        return (
          <code
            key={i}
            className="rounded bg-zinc-800/80 px-1 py-px font-mono text-[0.92em] text-zinc-100"
          >
            {node.text}
          </code>
        );
      case "strong":
        return (
          <strong key={i} className="font-semibold text-zinc-100">
            {inlines(node.children)}
          </strong>
        );
      case "em":
        return <em key={i}>{inlines(node.children)}</em>;
      case "link":
        return (
          <a
            key={i}
            href={node.href}
            title={node.href}
            target="_blank"
            rel="noopener noreferrer"
            className="text-indigo-300 underline decoration-indigo-500/50 underline-offset-2 hover:text-indigo-200"
          >
            {inlines(node.children)}
          </a>
        );
    }
  });
}

function blocks(nodes: Block[]): React.ReactNode[] {
  return nodes.map((node, i) => {
    switch (node.kind) {
      case "heading":
        return (
          <p key={i} className="font-semibold text-zinc-100">
            {inlines(node.inline)}
          </p>
        );
      case "paragraph":
        return (
          <p key={i} className="whitespace-pre-line">
            {inlines(node.inline)}
          </p>
        );
      case "code":
        return (
          <pre
            key={i}
            className="max-h-72 overflow-auto rounded-md border border-zinc-800 bg-zinc-950 p-2 font-mono text-[11px] leading-relaxed text-zinc-200"
          >
            {node.text}
          </pre>
        );
      case "list": {
        const items = node.items.map((item, j) => (
          <li key={j} className="whitespace-pre-line">
            {inlines(item)}
          </li>
        ));
        return node.ordered ? (
          <ol key={i} className="list-decimal space-y-0.5 pl-5">
            {items}
          </ol>
        ) : (
          <ul key={i} className="list-disc space-y-0.5 pl-5">
            {items}
          </ul>
        );
      }
      case "quote":
        return (
          <blockquote key={i} className="space-y-1.5 border-l-2 border-zinc-700 pl-2.5 text-zinc-300">
            {blocks(node.blocks)}
          </blockquote>
        );
    }
  });
}

/** *text* as Markdown, in the surrounding text's size and colour. */
export function Markdown({ text, className = "" }: { text: string; className?: string }) {
  const tree = useMemo(() => parseBlocks(text), [text]);
  return <div className={`space-y-1.5 break-words ${className}`}>{blocks(tree)}</div>;
}
