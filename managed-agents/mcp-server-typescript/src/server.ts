#!/usr/bin/env bun
// stdio transport, for Claude Desktop and Claude Code.
import { serveStdio } from "@modelcontextprotocol/server/stdio";
import { createServer } from "./tools";

serveStdio(createServer);
// stdout carries the protocol, so logs go to stderr.
console.error("[managed-agents-mcp] stdio server ready");
