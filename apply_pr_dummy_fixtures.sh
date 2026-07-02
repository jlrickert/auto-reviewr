#!/usr/bin/env bash
set -euo pipefail

# Create a PR that installs root-level fixtures in jlrickert/pr-dummy.
#
# These fixtures are the preimage for the diffs in examples/*.diff. Merge this
# PR before running ./apply_pr_dummy_example_patches.sh against the default
# branch, or set BASE_BRANCH to the fixture branch while testing.

REPO="${REPO:-jlrickert/pr-dummy}"
REPO_URL="${REPO_URL:-git@github.com:jlrickert/pr-dummy.git}"
BRANCH_PREFIX="${BRANCH_PREFIX:-pr-review-agent-fixtures}"
WORKDIR="${WORKDIR:-}"

die() {
  echo "$*" >&2
  exit 1
}

require_tools() {
  if ! command -v gh >/dev/null 2>&1; then
    die "GitHub CLI is required. Install gh, then run: gh auth login -h github.com"
  fi
  if ! auth_status="$(gh auth status -h github.com 2>&1)"; then
    echo "GitHub CLI is not authenticated for github.com." >&2
    echo "$auth_status" >&2
    echo "Run: gh auth login -h github.com" >&2
    exit 1
  fi
  if ! command -v git >/dev/null 2>&1; then
    die "git is required to clone, commit, and push the PR branch."
  fi
}

default_branch() {
  if [[ -n "${BASE_BRANCH:-}" ]]; then
    echo "$BASE_BRANCH"
    return
  fi
  gh repo view "$REPO" --json defaultBranchRef --jq '.defaultBranchRef.name'
}

prepare_workdir() {
  if [[ -z "$WORKDIR" ]]; then
    workdir="$(mktemp -d "${TMPDIR:-/tmp}/pr-dummy-fixtures.XXXXXX")"
    cleanup_workdir=true
  else
    workdir="$WORKDIR"
    cleanup_workdir=false
    mkdir -p "$workdir"
  fi
}

cleanup() {
  if [[ "${cleanup_workdir:-false}" == true ]]; then
    rm -rf "$workdir"
  fi
}

write_fixture_files() {
  mkdir -p src/db/schema src/factory src/lib src/models src/routes src/services src/tools

  cat >README.md <<'EOF'
# Kigo Core Server

Kigo Core Server is the main backend API for the Kigo platform.

## Getting Started

1. Clone the repository
2. Install dependencies

Run the local test suite before opening a PR.

## Environment Variables

Copy `.env.example` to `.env` and fill in the required values.

## Running Tests

```bash
cargo test
```
EOF

  cat >package.json <<'EOF'
{
  "name": "kigo-core-server-fixture",
  "private": true,
  "type": "module",
  "scripts": {
    "test": "vitest run",
    "typecheck": "tsc --noEmit"
  },
  "dependencies": {
    "drizzle-orm": "^0.31.0",
    "express": "^4.18.3",
    "zod": "^3.23.8"
  },
  "devDependencies": {
    "typescript": "^5.5.0",
    "vitest": "^1.6.0"
  }
}
EOF

  cat >src/db/connection.ts <<'EOF'
type QueryResult<T = Record<string, unknown>> = {
  rows: T[];
};

export const db = {
  async query<T = Record<string, unknown>>(_sql: string, _params: unknown[] = []): Promise<QueryResult<T>> {
    return { rows: [] };
  },
  select() {
    return {
      from() {
        return {
          where() {
            return {
              limit() {
                return [];
              },
            };
          },
        };
      },
    };
  },
};
EOF

  cat >src/logger.ts <<'EOF'
type LogFields = Record<string, unknown>;

function write(level: string, fields: LogFields, message: string): void {
  console.log(JSON.stringify({ level, message, ...fields }));
}

export const logger = {
  debug(fields: LogFields, message: string): void {
    write("debug", fields, message);
  },
  info(fields: LogFields, message: string): void {
    write("info", fields, message);
  },
  error(fields: LogFields, message: string): void {
    write("error", fields, message);
  },
};
EOF

  cat >src/config.ts <<'EOF'
export const config = {
  notificationServiceUrl: "https://notifications.example.test",
  notificationApiKey: "local-notification-token",
};
EOF

  cat >src/models/index.ts <<'EOF'
export interface Offer {
  id: string;
  expiryDate: Date;
  maxRedemptionsPerMember: number;
}

export interface Member {
  id: string;
  email: string;
  role: string;
}

export interface RedemptionHistory {
  countForOffer(offerId: string): number;
}
EOF

  cat >src/types.ts <<'EOF'
export interface User {
  id: string;
  email: string;
  preferredChannel?: "email" | "sms" | "push";
}

export interface TraceData {
  id: string;
  payload: unknown;
}

export interface ObservationInput {
  domain: string;
  pattern: string;
  description: string;
  sourceTraceIds: string[];
}
EOF

  cat >src/routes/users.ts <<'EOF'
import { Router } from "express";
import type { Request, Response } from "express";
import { db } from "../db/connection.js";

const router = Router();

router.get("/users/:id", async (req: Request, res: Response) => {
  const result = await db.query("SELECT id, name, email, role FROM users WHERE id = $1", [req.params.id]);
  if (result.rows.length === 0) {
    res.status(404).json({ error: "User not found" });
    return;
  }
});

router.post("/users", async (req: Request, res: Response) => {
  const { name, email, role } = req.body;
  const result = await db.query(
    "INSERT INTO users (name, email, role) VALUES ($1, $2, $3) RETURNING id",
    [name, email, role],
  );
  res.status(201).json(result.rows[0]);
});

export default router;
EOF

  cat >src/lib/offer-eligibility.ts <<'EOF'
import { db } from "../db/connection.js";
import type { Offer, Member } from "../models/index.js";

/**
 * Check if a member is eligible to redeem an offer.
 * Returns true if the member can redeem, false otherwise.
 */
export async function checkEligibility(
  offer: Offer,
  member: Member,
  options?: { skipExpiry?: boolean },
): Promise<boolean> {
  if (!options?.skipExpiry && offer.expiryDate < new Date()) {
    return false;
  }

  const redemptionCount = await db.query(
    `SELECT COUNT(*) FROM redemptions WHERE offer_id = $1 AND member_id = $2`,
    [offer.id, member.id],
  );

  const count = parseInt(redemptionCount.rows[0].count, 10);
  return count < offer.maxRedemptionsPerMember;
}
EOF

  cat >src/services/notification-service.ts <<'EOF'
import { logger } from "../logger.js";
import { config } from "../config.js";

interface NotificationPayload {
  title: string;
  body: string;
  channel: "email" | "sms" | "push";
}

export async function sendNotification(payload: NotificationPayload): Promise<void> {
  logger.info({ channel: payload.channel }, "Sending notification");
  // existing implementation...
}
EOF

  cat >src/db/schema/observations.ts <<'EOF'
import { pgTable, uuid, text, timestamp, jsonb, index } from "drizzle-orm/pg-core";

export const observations = pgTable(
  "observations",
  {
    id: uuid("id").primaryKey().defaultRandom(),
    domain: text("domain").notNull(),
    pattern: text("pattern").notNull(),
    description: text("description").notNull(),
    sourceTraceIds: jsonb("source_trace_ids").notNull().$type<string[]>().default([]),
    metadata: jsonb("metadata").$type<Record<string, unknown>>(),
    createdAt: timestamp("created_at", { withTimezone: true }).notNull().defaultNow(),
  },
  (table) => ({
    domainPatternIdx: index("observations_domain_pattern_idx").on(table.domain, table.pattern),
  }),
);
EOF

  cat >src/tools/write-observation.ts <<'EOF'
import { z } from "zod";
import { db } from "../db/connection.js";

const inputSchema = z.object({
  domain: z.string().describe("Category of the observation"),
  pattern: z.string().describe("Short identifier for the pattern"),
  description: z.string().describe("Detailed description of the pattern"),
  sourceTraceIds: z.array(z.string()).describe("Honeycomb trace IDs"),
});

export type ObservationWriteInput = z.infer<typeof inputSchema>;

export async function createObservation(input: ObservationWriteInput): Promise<void> {
  inputSchema.parse(input);
  await db.query(
    "INSERT INTO observations (domain, pattern, description, source_trace_ids) VALUES ($1, $2, $3, $4)",
    [input.domain, input.pattern, input.description, input.sourceTraceIds],
  );
}
EOF

  cat >src/tools/search-observations.ts <<'EOF'
import { eq, ilike } from "drizzle-orm";
import { z } from "zod";
import { db } from "../db/connection.js";
import { observations } from "../db/schema/observations.js";
import type { Tool } from "./types.js";

const inputSchema = z.object({
  domain: z.string().optional(),
  patternKeyword: z.string().optional(),
  limit: z.number().optional().default(50),
});

export const factorySearchObservations: Tool = {
  name: "factory.searchObservations",
  description: "Search stored factory observations",
  inputSchema,
  async execute(input: unknown) {
    const query = inputSchema.parse(input);
    const conditions = [];

        if (query.domain) conditions.push(eq(observations.domain, query.domain));
        if (query.patternKeyword) conditions.push(ilike(observations.pattern, `%${query.patternKeyword}%`));

        const results = await db
          .select()
          .from(observations)
          .where(conditions)
          .limit(query.limit);

    return results;
  },
};
EOF

  cat >src/tools/types.ts <<'EOF'
export interface Tool {
  name: string;
  description: string;
  inputSchema: unknown;
  execute(input: unknown): Promise<unknown>;
}
EOF

  cat >src/factory/compound-agent.ts <<'EOF'
import type { TraceData, ObservationInput } from "../types.js";
import { createObservation } from "../tools/write-observation.js";

function parseTrace(traceData: TraceData): { observations: ObservationInput[] } {
  return {
    observations: [
      {
        domain: "checkout",
        pattern: `trace-${traceData.id}`,
        description: "Synthetic observation from trace data.",
        sourceTraceIds: [traceData.id],
      },
    ],
  };
}

export async function extractObservations(traceData: TraceData): Promise<void> {
  const parsed = parseTrace(traceData);

  // Parse and store observations
  for (const obs of parsed.observations) {
    await createObservation({
      domain: obs.domain,
      pattern: obs.pattern,
      description: obs.description,
      sourceTraceIds: obs.sourceTraceIds,
    });
  }
}
EOF
}

require_tools
BASE_BRANCH="$(default_branch)"
if [[ -z "$BASE_BRANCH" ]]; then
  die "Could not determine the default branch for $REPO. Set BASE_BRANCH explicitly."
fi

timestamp="$(date -u +%Y%m%d-%H%M%S)"
branch="${BRANCH_PREFIX}-${timestamp}"
title="Install PR review example fixtures ${timestamp}"

prepare_workdir
trap cleanup EXIT

echo "Cloning $REPO_URL into $workdir"
if ! git clone "$REPO_URL" "$workdir/repo"; then
  echo "Could not clone $REPO_URL." >&2
  echo "Confirm SSH access works: ssh -T git@github.com" >&2
  echo "Or override REPO_URL with an HTTPS URL for this run." >&2
  exit 1
fi
cd "$workdir/repo"

git fetch origin "$BASE_BRANCH"
git switch -c "$branch" "origin/$BASE_BRANCH"

if ! git config user.name >/dev/null; then
  git config user.name "PR Review Agent Smoke"
fi
if ! git config user.email >/dev/null; then
  git config user.email "pr-review-agent-smoke@users.noreply.github.com"
fi

write_fixture_files

git add README.md package.json src
if git diff --cached --quiet; then
  echo "Fixture files already match $BASE_BRANCH; no PR created."
  exit 0
fi

git commit -m "Install PR review example fixtures"
git push --set-upstream origin "$branch"

gh pr create \
  --repo "$REPO" \
  --base "$BASE_BRANCH" \
  --head "$branch" \
  --title "$title" \
  --body "Installs root-level fixtures that match the preimage of the review-agent example diffs."
