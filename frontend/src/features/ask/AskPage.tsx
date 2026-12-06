/**
 * C Ask: single-turn questions over the workspace's documents (`POST /v1/rag/query`), with the
 * evidence next to the answer. See presentation.ts for the state and error mapping and
 * askSession.ts for submission, Stop and the in-memory session.
 */
import * as DialogPrimitive from "@radix-ui/react-dialog";
import {
  AlertTriangle,
  ChevronDown,
  ChevronRight,
  Copy,
  CornerDownLeft,
  FileText,
  Info,
  MessageSquareText,
  PanelRight,
  Square,
  X,
} from "lucide-react";
import { useEffect, useMemo, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import { Link, useLocation, useSearchParams } from "react-router";
import { useQueryClient } from "@tanstack/react-query";
import { isApiError } from "@/api/errors";
import { keys } from "@/api/keys";
import type { ModelOut, QueryResponse } from "@/api/types";
import { useCurrentSession } from "@/auth/SessionProvider";
import { Button, buttonVariants } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { EmptyState } from "@/components/ui/feedback";
import { useToast } from "@/components/ui/toast";
import { Tooltip } from "@/components/ui/tooltip";
import { useRetryCountdown } from "@/features/auth/useRetryCountdown";
import { useDocument } from "@/features/knowledge/queries";
import { useUploads } from "@/features/knowledge/UploadProvider";
import { cn } from "@/lib/cn";
import { isPublicDemo } from "@/lib/publicDemo";
import { useMediaQuery } from "@/lib/useMediaQuery";
import { parseAnswer, type Inline } from "./answerText";
import { useAsk, useModels } from "./AskProvider";
import type { AskOptions, Turn } from "./askSession";
import {
  answerView,
  COUNTER_FROM,
  DEFAULT_CHOICE,
  errorView,
  generationLabel,
  MAX_QUESTION_CHARS,
  MAX_SOURCES,
  MIN_SOURCES,
  modelChoices,
  questionProblem,
  splitCitations,
} from "./presentation";
import { ConversationBar } from "./ConversationBar";
import { SourcesPanel } from "./SourcesPanel";

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function useElapsedSeconds(startedAt: number, active: boolean): number {
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    if (!active) return;
    const id = setInterval(() => setNow(Date.now()), 500);
    return () => clearInterval(id);
  }, [active]);
  return Math.max(0, Math.floor((now - startedAt) / 1000));
}

// ----------------------------------------------------------------------------- model picker

function ModelPicker({
  value,
  onChange,
}: {
  value: string | null;
  onChange: (alias: string | null) => void;
}) {
  const { allowed, query } = useModels();
  if (!allowed) return null; // without gateway:use the server default is always used
  const choices = query.data ? modelChoices(query.data.items) : [DEFAULT_CHOICE];
  const current = choices.find((c) => c.alias === value) ?? DEFAULT_CHOICE;
  const unavailable = choices.filter((c) => !c.available);
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button variant="secondary" aria-label={`Model: ${current.label}. Change model`}>
          <span className="text-fg-muted">Model</span>
          {current.label}
          <ChevronDown aria-hidden="true" />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" side="top" className="w-[320px]">
        <DropdownMenuLabel>Answer model (this session)</DropdownMenuLabel>
        <DropdownMenuRadioGroup
          value={current.alias ?? ""}
          onValueChange={(v) => onChange(v || null)}
        >
          {choices.map((choice) => (
            <DropdownMenuRadioItem
              key={choice.alias ?? "default"}
              value={choice.alias ?? ""}
              disabled={!choice.available}
              className="h-auto items-start py-1.5"
            >
              <span className="flex flex-col">
                <span>{choice.label}</span>
                <span className="text-caption font-normal text-fg-muted">
                  {choice.available ? choice.detail : "Not available"}
                </span>
              </span>
            </DropdownMenuRadioItem>
          ))}
        </DropdownMenuRadioGroup>
        {query.isPending ? (
          <p className="px-2 py-1.5 text-small text-fg-muted">Loading models…</p>
        ) : null}
        {query.isError ? (
          <>
            <DropdownMenuSeparator />
            <p className="px-2 pt-1.5 text-small text-fg-muted">
              Couldn&apos;t load the model list. The default model still works.
            </p>
            <DropdownMenuItem onSelect={() => void query.refetch()}>Try again</DropdownMenuItem>
          </>
        ) : null}
        {unavailable.length > 0 ? (
          <>
            <DropdownMenuSeparator />
            {unavailable.map((choice) => (
              <p key={choice.alias} className="px-2 py-1 text-small text-fg-muted">
                <span className="text-fg">{choice.label}:</span> {choice.unavailableReason}
              </p>
            ))}
          </>
        ) : null}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

// ----------------------------------------------------------------------------- answer text

function CitationChip({
  label,
  response,
  onSelect,
}: {
  label: string;
  response: QueryResponse;
  onSelect: (label: string) => void;
}) {
  const citation = response.citations.find((c) => c.label === label);
  const chip = (
    <button
      type="button"
      onClick={() => onSelect(label)}
      aria-label={`Source ${label}${citation ? `: ${citation.filename}` : ""}. Show in sources`}
      className="mx-0.5 inline-flex h-5 items-center rounded border border-accent/50 px-1 align-baseline font-mono text-caption text-accent transition-colors hover:bg-accent hover:text-accent-fg"
    >
      {label}
    </button>
  );
  if (!citation) return chip;
  return (
    <Tooltip
      side="top"
      content={
        <span className="block max-w-[320px]">
          <span className="block font-medium">{citation.filename}</span>
          <span className="block text-fg-muted">{citation.excerpt.slice(0, 140)}…</span>
        </span>
      }
    >
      {chip}
    </Tooltip>
  );
}

function Inlines({
  inlines,
  response,
  onSelect,
}: {
  inlines: Inline[];
  response: QueryResponse;
  onSelect: (label: string) => void;
}) {
  return (
    <>
      {inlines.map((inline, index) =>
        inline.type === "citation" ? (
          <CitationChip key={index} label={inline.label} response={response} onSelect={onSelect} />
        ) : (
          <span
            key={index}
            className={cn(
              inline.unsupported &&
                "underline decoration-warning decoration-dotted underline-offset-4",
            )}
          >
            {inline.text}
          </span>
        ),
      )}
    </>
  );
}

/** The answer as text nodes only: no HTML from the model is ever interpreted. */
function AnswerText({
  response,
  onSelect,
}: {
  response: QueryResponse;
  onSelect: (label: string) => void;
}) {
  const blocks = useMemo(
    () =>
      parseAnswer(
        response.answer.text ?? "",
        response.citations.map((c) => c.label),
        response.answer.unsupported_sentences,
      ),
    [response],
  );
  return (
    <div className="flex max-w-reading flex-col gap-4 text-answer text-fg">
      {blocks.map((block, index) =>
        block.type === "paragraph" ? (
          <p key={index}>
            <Inlines inlines={block.inlines} response={response} onSelect={onSelect} />
          </p>
        ) : block.ordered ? (
          <ol key={index} className="ml-5 flex list-decimal flex-col gap-1">
            {block.items.map((item, i) => (
              <li key={i}>
                <Inlines inlines={item} response={response} onSelect={onSelect} />
              </li>
            ))}
          </ol>
        ) : (
          <ul key={index} className="ml-5 flex list-disc flex-col gap-1">
            {block.items.map((item, i) => (
              <li key={i}>
                <Inlines inlines={item} response={response} onSelect={onSelect} />
              </li>
            ))}
          </ul>
        ),
      )}
    </div>
  );
}

// ----------------------------------------------------------------------------- turns

function Notice({
  tone,
  title,
  children,
}: {
  tone: "neutral" | "warning";
  title: string;
  children?: ReactNode;
}) {
  return (
    <div
      className={cn(
        "max-w-reading border-l-2 py-1 pl-5",
        tone === "warning" ? "border-warning" : "border-border-strong",
      )}
    >
      <p className="flex items-center gap-2 text-body font-medium text-fg">
        {tone === "warning" ? (
          <AlertTriangle className="size-4 text-warning" aria-hidden="true" />
        ) : (
          <Info className="size-4 text-fg-muted" aria-hidden="true" />
        )}
        {title}
      </p>
      {children ? <div className="mt-1 text-body text-fg-muted">{children}</div> : null}
    </div>
  );
}

function DoneTurn({
  turn,
  response,
  models,
  onSelectSource,
  onShowSources,
  onRephrase,
  onAskWith,
}: {
  turn: Turn;
  response: QueryResponse;
  models: readonly ModelOut[] | undefined;
  onSelectSource: (label: string) => void;
  onShowSources: () => void;
  onRephrase: () => void;
  onAskWith: (overrides: Partial<AskOptions>) => void;
}) {
  const toast = useToast();
  const uploads = useUploads();
  const view = answerView(response, { publicDemo: isPublicDemo() });
  const { cited } = splitCitations(response);
  const { answer } = response;
  const quality = models?.find((m) => m.tier === "quality" && m.available);
  const usedQuality = models?.some(
    (m) => m.model === answer.generation?.model && m.tier === "quality",
  );
  const label = generationLabel(response, models);
  const aboutCited = turn.about ? cited.some((c) => c.document_id === turn.about?.id) : null;

  return (
    <div className="flex flex-col gap-3">
      {view.kind === "answered" ? (
        <>
          <AnswerText response={response} onSelect={onSelectSource} />
          {cited.length === 0 ? (
            <Notice tone="warning" title="This answer cites no sources">
              Nothing ties it to your documents. Check it before relying on it.
            </Notice>
          ) : null}
          {answer.unsupported_sentences.length > 0 ? (
            <details className="group max-w-reading border-l-2 border-warning py-1 pl-5">
              <summary className="flex cursor-pointer list-none items-center gap-2 text-body font-medium text-fg">
                <AlertTriangle className="size-4 text-warning" aria-hidden="true" />
                {answer.unsupported_sentences.length === 1
                  ? "1 sentence isn't clearly supported by its cited source"
                  : `${answer.unsupported_sentences.length} sentences aren't clearly supported by their cited sources`}
                <ChevronRight
                  className="size-3.5 transition-transform group-open:rotate-90"
                  aria-hidden="true"
                />
              </summary>
              <p className="mt-2 text-small text-fg-muted">
                A warning to check these, not a verdict. They are underlined in the answer.
              </p>
              <ul className="ml-5 mt-2 flex list-disc flex-col gap-1 text-body text-fg-muted">
                {answer.unsupported_sentences.map((sentence, i) => (
                  <li key={i}>{sentence}</li>
                ))}
              </ul>
            </details>
          ) : null}
          {answer.generation?.finish_reason === "length" ? (
            <p className="text-small text-fg-muted">
              The answer reached the length limit and may be cut off.
            </p>
          ) : null}
          {answer.generation?.finish_reason === "content_filter" ? (
            <p className="text-small text-fg-muted">
              The model&apos;s provider ended this answer early.
            </p>
          ) : null}
        </>
      ) : (
        <Notice tone="neutral" title={view.title ?? ""}>
          {view.body}
          {/* What the model said about the missing information, shown as its words, not an answer. */}
          {view.kind === "insufficient_evidence" && answer.text ? (
            <p className="mt-2 border-l-2 border-border pl-3 text-small">
              Model note: {answer.text}
            </p>
          ) : null}
        </Notice>
      )}

      {turn.about && aboutCited !== null && view.kind === "answered" ? (
        <p className="text-small text-fg-muted">
          {aboutCited
            ? `This answer cites ${turn.about.filename}.`
            : `This answer doesn't cite ${turn.about.filename}. Orbyte searched the whole workspace.`}
        </p>
      ) : null}

      <div className="flex flex-wrap items-center gap-x-3 gap-y-2 text-small text-fg-muted">
        {label ? <span data-testid="generation">{label}</span> : null}
        {response.citations.length > 0 ? (
          <button
            type="button"
            className="rounded underline underline-offset-2 hover:text-fg"
            onClick={onShowSources}
          >
            {view.sources === "evidence"
              ? `${cited.length} cited · ${response.citations.length} retrieved`
              : `${response.citations.length} retrieved`}
          </button>
        ) : null}
        {view.kind === "answered" && answer.text ? (
          <button
            type="button"
            className="inline-flex items-center gap-1 rounded hover:text-fg"
            onClick={() =>
              void navigator.clipboard?.writeText(answer.text ?? "").then(
                () => toast({ title: "Answer copied.", tone: "success" }),
                () => toast({ title: "Couldn't copy the answer.", tone: "error" }),
              )
            }
          >
            <Copy className="size-3.5" aria-hidden="true" />
            Copy
          </button>
        ) : null}
        {view.kind !== "answered" ? (
          <button
            type="button"
            className="rounded underline underline-offset-2 hover:text-fg"
            onClick={onRephrase}
          >
            Rephrase
          </button>
        ) : null}
        {view.kind === "no_evidence" && uploads.allowed ? (
          <button
            type="button"
            className="rounded underline underline-offset-2 hover:text-fg"
            onClick={() => uploads.openDialog()}
          >
            Upload documents
          </button>
        ) : null}
        {quality && !usedQuality && answer.generation && view.kind !== "sources_only" ? (
          <button
            type="button"
            className="rounded underline underline-offset-2 hover:text-fg"
            onClick={() => onAskWith({ model: quality.model, sourcesOnly: false })}
          >
            Ask again with Quality
          </button>
        ) : null}
        <span
          className="font-mono text-caption font-normal text-fg-subtle"
          title="Reference for support"
        >
          ref {response.request_id.slice(0, 12)}
        </span>
      </div>
    </div>
  );
}

function ErrorTurn({
  turn,
  onRetry,
  onAskDefault,
  onRefreshModels,
}: {
  turn: Turn;
  onRetry: () => void;
  onAskDefault: () => void;
  onRefreshModels: () => void;
}) {
  const view = errorView(turn.error, turn.options.model !== null && !turn.options.sourcesOnly);
  const [left, start] = useRetryCountdown();
  useEffect(() => {
    if (view.retryAfter) start(view.retryAfter);
    // Start once per error.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [turn.id]);
  const api = isApiError(turn.error) ? turn.error : null;
  return (
    <div
      role="alert"
      className="flex max-w-reading flex-col gap-2 border-l-2 border-danger py-1 pl-5"
    >
      <p className="flex items-center gap-2 text-body font-medium text-fg">
        <AlertTriangle className="size-4 text-danger" aria-hidden="true" />
        {view.title}
      </p>
      <p className="text-body text-fg-muted">{view.message}</p>
      <div className="flex flex-wrap items-center gap-2">
        {view.actions.includes("retry") ? (
          <Button variant="secondary" disabled={left > 0} onClick={onRetry}>
            {left > 0 ? `Try again in ${left} s` : "Try again"}
          </Button>
        ) : null}
        {view.actions.includes("ask_default") ? (
          <Button variant="secondary" onClick={onAskDefault}>
            Ask with the default model
          </Button>
        ) : null}
        {view.actions.includes("refresh_models") ? (
          <Button variant="secondary" onClick={onRefreshModels}>
            Choose a model
          </Button>
        ) : null}
        {view.actions.includes("sign_in") ? (
          <Link to="/login" className={buttonVariants({ variant: "secondary" })}>
            Sign in
          </Link>
        ) : null}
        {api && (api.code || api.status || api.requestId) ? (
          <details className="group text-small text-fg-muted">
            <summary className="flex cursor-pointer list-none items-center gap-1 rounded hover:text-fg">
              <ChevronRight
                className="size-3 transition-transform group-open:rotate-90"
                aria-hidden="true"
              />
              Details
            </summary>
            <dl className="mt-2 grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 font-mono text-mono">
              {api.code ? (
                <>
                  <dt>Code</dt>
                  <dd>{api.code}</dd>
                </>
              ) : null}
              {api.status ? (
                <>
                  <dt>Status</dt>
                  <dd>{api.status}</dd>
                </>
              ) : null}
              {api.requestId ? (
                <>
                  <dt>Reference</dt>
                  <dd className="select-all break-all">{api.requestId}</dd>
                </>
              ) : null}
            </dl>
          </details>
        ) : null}
      </div>
    </div>
  );
}

function PendingTurn({
  turn,
  models,
  onStop,
}: {
  turn: Turn;
  models: readonly ModelOut[] | undefined;
  onStop: () => void;
}) {
  const seconds = useElapsedSeconds(turn.startedAt, true);
  const quality = models?.some((m) => m.model === turn.options.model && m.tier === "quality");
  return (
    <div className="flex flex-col gap-2">
      <div className="flex items-center gap-3">
        <span
          className="size-4 animate-spin rounded-full border-2 border-border-strong border-t-accent"
          aria-hidden="true"
        />
        <p role="status" className="tabular text-body text-fg-muted">
          {turn.options.sourcesOnly
            ? "Searching your documents"
            : "Searching your documents and writing an answer"}
          … {seconds} s
        </p>
        <Button variant="secondary" onClick={onStop}>
          <Square aria-hidden="true" />
          Stop
        </Button>
      </div>
      {turn.draft ? (
        <p
          data-testid="answer-draft"
          className="whitespace-pre-wrap break-words text-answer text-fg-muted"
        >
          {turn.draft}
        </p>
      ) : (
        <p className="text-small text-fg-muted">
          {turn.options.sourcesOnly
            ? "Sources appear when the search is done."
            : quality
              ? "Quality model: usually 10–30 seconds. The answer appears as it is written."
              : seconds >= 15
                ? "Still working. The answer appears as it is written."
                : "The answer appears as it is written."}
        </p>
      )}
    </div>
  );
}

// ----------------------------------------------------------------------------- page

export function AskPage() {
  const { me } = useCurrentSession();
  const ask = useAsk();
  const { session, turns, pending, draft, setDraft, options, setOptions, about, setAbout } = ask;
  const models = useModels();
  const modelList = models.query.data?.items;
  const client = useQueryClient();
  const location = useLocation();
  const [params, setParams] = useSearchParams();
  const wide = useMediaQuery("(min-width: 1280px)");
  const textarea = useRef<HTMLTextAreaElement>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [activeId, setActiveId] = useState<number | null>(null);
  const [highlighted, setHighlighted] = useState<string | null>(null);
  const [sheetOpen, setSheetOpen] = useState(false);
  const [aboutNotice, setAboutNotice] = useState<string | null>(null);
  const [announcement, setAnnouncement] = useState("");
  const base = `/w/${me.tenant.slug}`;
  const publicDemo = isPublicDemo();

  // ---- "Ask about this document" (?about=<document id>) ----
  const aboutParam = params.get("about");
  const aboutId = aboutParam && UUID.test(aboutParam) ? aboutParam : undefined;
  const aboutDoc = useDocument(aboutId);
  useEffect(() => {
    if (aboutParam === null) return;
    const done = (notice: string | null) => {
      setAboutNotice(notice);
      const next = new URLSearchParams(params);
      next.delete("about");
      setParams(next, { replace: true });
    };
    if (!aboutId) return done("That document link isn't valid, so no document was selected.");
    if (aboutDoc.data) {
      // Fetched through this workspace's API: it exists and belongs to the active workspace.
      setAbout({ id: aboutDoc.data.id, filename: aboutDoc.data.filename });
      if (!draft.trim()) setDraft(`In ${aboutDoc.data.filename}, `);
      done(null);
      textarea.current?.focus();
    } else if (aboutDoc.isError) {
      done("That document doesn't exist in this workspace (it may have been deleted).");
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps -- runs when the lookup settles
  }, [aboutParam, aboutId, aboutDoc.data, aboutDoc.isError]);

  // ---- arriving from elsewhere: focus the composer ("/"), or reopen a question (Overview) ----
  const navState = location.state as { focusComposer?: number; turnId?: number } | null;
  useEffect(() => {
    if (navState?.focusComposer) textarea.current?.focus();
    if (navState?.turnId) {
      setActiveId(navState.turnId);
      document.getElementById(`turn-${navState.turnId}`)?.scrollIntoView({ block: "start" });
    }
  }, [navState?.focusComposer, navState?.turnId]);

  // ---- follow the newest turn; announce results ----
  const last = turns.at(-1);
  const seen = useRef<{ id: number; state: string } | null>(null);
  useEffect(() => {
    if (!last) return;
    const previous = seen.current;
    seen.current = { id: last.id, state: last.state };
    if (previous?.id !== last.id) {
      setActiveId(last.id);
      setHighlighted(null);
      document
        .getElementById(`turn-${last.id}`)
        ?.scrollIntoView?.({ block: "start", behavior: "smooth" });
      return;
    }
    if (previous.state === "pending" && last.state !== "pending") {
      if (last.state === "done" && last.response) {
        const view = answerView(last.response);
        const cited = splitCitations(last.response).cited.length;
        setAnnouncement(
          view.kind === "answered" ? `Answer ready, ${cited} sources cited.` : `${view.title}.`,
        );
      } else if (last.state === "stopped") {
        setAnnouncement("Stopped waiting for the answer.");
        if (!draft.trim()) setDraft(last.question); // keep the question for another try
      } else if (last.state === "error") {
        setAnnouncement("The question failed.");
        if (!draft.trim()) setDraft(last.question);
      }
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps -- reacts to the last turn only
  }, [last?.id, last?.state]);

  const active = turns.find((t) => t.id === activeId) ?? null;
  const activeResponse = active?.response ?? null;

  const submit = () => {
    if (pending) return;
    const issue = questionProblem(draft);
    setProblem(issue);
    if (issue) return textarea.current?.focus();
    if (session.ask(draft, options, about) !== null) setDraft("");
  };

  const onKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
      event.preventDefault();
      submit();
    }
  };

  const selectSource = (turnId: number, label: string) => {
    setActiveId(turnId);
    setHighlighted(label);
    if (!wide) setSheetOpen(true);
  };

  const showSources = (turnId: number) => {
    setActiveId(turnId);
    setHighlighted(null);
    if (!wide) setSheetOpen(true);
  };

  const panel = <SourcesPanel response={activeResponse} highlighted={highlighted} />;

  return (
    <div className="flex items-start gap-6">
      <div className="mx-auto flex min-h-[calc(100vh-128px)] w-full max-w-[760px] flex-col">
        <p role="status" aria-live="polite" className="sr-only">
          {announcement}
        </p>
        <ConversationBar
          session={session}
          busy={pending !== null}
          onChanged={() => {
            setActiveId(null);
            setHighlighted(null);
          }}
        />
        <div className="flex-1">
          {turns.length === 0 ? (
            <EmptyState
              icon={<MessageSquareText />}
              title="Ask your documents"
              body={
                publicDemo
                  ? "This demo is retrieval-only. Ask a question to see the passages Orbyte finds in the sample documents, each with its citation. No answer is generated, because no inference model is configured. Your questions are saved in a conversation only you can see."
                  : "Answers come only from this workspace's documents, and show the passages they rely on. Questions and answers are saved in a conversation only you can see, and follow-up questions take earlier answers into account."
              }
              secondary={
                <Link to={`${base}/knowledge`} className={buttonVariants({ variant: "secondary" })}>
                  Open Knowledge Base
                </Link>
              }
            />
          ) : (
            <ol aria-label="Questions in this session" className="flex flex-col gap-12 pb-8">
              {turns.map((turn) => (
                <li key={turn.id} id={`turn-${turn.id}`} className="scroll-mt-4">
                  <article
                    aria-label={`Question: ${turn.question}`}
                    className="flex flex-col gap-3"
                  >
                    <h2 className="whitespace-pre-wrap break-words text-[22px] font-semibold leading-[30px] tracking-[-0.02em] text-fg">
                      {turn.question}
                    </h2>
                    {turn.about ? (
                      <p className="flex items-center gap-1.5 text-small text-fg-muted">
                        <FileText className="size-3.5" aria-hidden="true" />
                        Asked from {turn.about.filename}
                      </p>
                    ) : null}
                    {turn.state === "pending" ? (
                      <PendingTurn turn={turn} models={modelList} onStop={() => session.stop()} />
                    ) : turn.state === "done" && turn.response ? (
                      <DoneTurn
                        turn={turn}
                        response={turn.response}
                        models={modelList}
                        onSelectSource={(label) => selectSource(turn.id, label)}
                        onShowSources={() => showSources(turn.id)}
                        onRephrase={() => {
                          setDraft(turn.question);
                          textarea.current?.focus();
                        }}
                        onAskWith={(overrides) => session.retry(turn.id, overrides)}
                      />
                    ) : turn.state === "stopped" ? (
                      <div className="flex flex-wrap items-center gap-3">
                        <p className="text-body text-fg-muted">
                          Stopped. Orbyte stopped waiting; the server may still finish this request.
                        </p>
                        <Button
                          variant="secondary"
                          disabled={Boolean(pending)}
                          onClick={() => session.retry(turn.id)}
                        >
                          Ask again
                        </Button>
                      </div>
                    ) : (
                      <ErrorTurn
                        turn={turn}
                        onRetry={() => session.retry(turn.id)}
                        onAskDefault={() => session.retry(turn.id, { model: null })}
                        onRefreshModels={() => {
                          setOptions({ model: null });
                          void client.invalidateQueries({ queryKey: keys.models(me.tenant.id) });
                          textarea.current?.focus();
                        }}
                      />
                    )}
                  </article>
                </li>
              ))}
            </ol>
          )}
        </div>

        {/* Composer */}
        <div className="sticky bottom-0 -mx-1 bg-bg px-1 pb-2 pt-3">
          {aboutNotice ? (
            <p className="mb-2 flex items-start gap-2 text-small text-fg-muted">
              <Info className="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />
              {aboutNotice}
            </p>
          ) : null}
          {about ? (
            <div className="mb-3 flex items-start gap-2 border-l-2 border-border py-1 pl-3">
              <FileText className="mt-0.5 size-4 shrink-0 text-fg-subtle" aria-hidden="true" />
              <p className="flex-1 text-small text-fg-muted">
                Asking about{" "}
                <Link
                  to={`${base}/knowledge/${about.id}`}
                  className="rounded font-medium text-fg underline underline-offset-2"
                >
                  {about.filename}
                </Link>
                . Orbyte searches every document in this workspace; it can&apos;t limit a question
                to one document yet. Naming the document in your question helps.
              </p>
              <button
                type="button"
                aria-label={`Stop asking about ${about.filename}`}
                className="rounded p-0.5 text-fg-muted hover:text-fg"
                onClick={() => setAbout(null)}
              >
                <X className="size-4" aria-hidden="true" />
              </button>
            </div>
          ) : null}
          <form
            noValidate
            onSubmit={(event) => {
              event.preventDefault();
              submit();
            }}
            className="rounded-lg border border-border-strong/70 bg-surface transition-colors focus-within:border-focus"
          >
            <label htmlFor="ask-question" className="sr-only">
              Your question
            </label>
            <textarea
              id="ask-question"
              ref={textarea}
              rows={2}
              value={draft}
              maxLength={MAX_QUESTION_CHARS}
              placeholder="Ask about your documents…"
              aria-invalid={Boolean(problem)}
              aria-describedby={problem ? "ask-problem" : "ask-hint"}
              onChange={(event) => {
                setDraft(event.target.value);
                if (problem) setProblem(null);
              }}
              onKeyDown={onKeyDown}
              className="block max-h-48 min-h-[56px] w-full resize-y bg-transparent px-3 pt-3 text-body text-fg outline-none placeholder:text-fg-subtle"
            />
            <div className="flex flex-wrap items-center gap-2 px-2 pb-2">
              <ModelPicker
                value={options.sourcesOnly ? null : options.model}
                onChange={(model) => setOptions({ model })}
              />
              <label className="flex h-8 items-center gap-2 px-1 text-small text-fg-muted">
                <input
                  type="checkbox"
                  className="size-4 accent-[rgb(var(--accent))]"
                  checked={options.sourcesOnly}
                  onChange={(event) => setOptions({ sourcesOnly: event.target.checked })}
                />
                Sources only
              </label>
              <label className="flex h-8 items-center gap-2 px-1 text-small text-fg-muted">
                Passages
                <select
                  className="h-7 rounded-md border border-border-strong bg-surface px-1 text-small text-fg"
                  value={options.limit}
                  onChange={(event) => setOptions({ limit: Number(event.target.value) })}
                >
                  {Array.from(
                    { length: MAX_SOURCES - MIN_SOURCES + 1 },
                    (_, i) => i + MIN_SOURCES,
                  ).map((n) => (
                    <option key={n} value={n}>
                      {n}
                    </option>
                  ))}
                </select>
              </label>
              <span className="ml-auto flex items-center gap-3">
                {draft.length >= COUNTER_FROM ? (
                  <span
                    className="tabular text-caption font-normal text-fg-muted"
                    aria-live="polite"
                  >
                    {draft.length.toLocaleString("en")} / {MAX_QUESTION_CHARS.toLocaleString("en")}
                  </span>
                ) : null}
                {pending ? (
                  <Button
                    key="stop"
                    type="button"
                    variant="secondary"
                    onClick={() => session.stop()}
                  >
                    <Square aria-hidden="true" />
                    Stop
                  </Button>
                ) : (
                  <Button key="ask" type="submit" variant="primary">
                    {options.sourcesOnly ? "Find sources" : "Ask"}
                    <CornerDownLeft aria-hidden="true" />
                  </Button>
                )}
              </span>
            </div>
          </form>
          {problem ? (
            <p id="ask-problem" role="alert" className="mt-1.5 text-small text-danger">
              {problem}
            </p>
          ) : (
            <p
              id="ask-hint"
              className="mt-1.5 flex flex-wrap items-center justify-between gap-2 text-caption font-normal text-fg-subtle"
            >
              <span>
                Enter to send · Shift+Enter for a new line · {publicDemo ? "questions" : "answers"}{" "}
                are saved to your conversation
              </span>
              {turns.length > 0 && !pending ? (
                <button
                  type="button"
                  className="rounded underline underline-offset-2 hover:text-fg"
                  onClick={() => {
                    session.startNew();
                    setActiveId(null);
                  }}
                >
                  New conversation
                </button>
              ) : null}
            </p>
          )}
        </div>
      </div>

      {wide ? (
        <aside
          aria-label="Sources"
          className="sticky top-0 max-h-[calc(100vh-104px)] w-[380px] shrink-0 overflow-y-auto border-l border-border pl-8"
        >
          <h2 className="mb-3 text-body font-medium text-fg">Sources</h2>
          {panel}
        </aside>
      ) : (
        <>
          {activeResponse ? (
            <Button
              variant="secondary"
              className="fixed right-4 top-[68px] z-10"
              onClick={() => setSheetOpen(true)}
            >
              <PanelRight aria-hidden="true" />
              Sources ({activeResponse.citations.length})
            </Button>
          ) : null}
          <DialogPrimitive.Root open={sheetOpen} onOpenChange={setSheetOpen}>
            <DialogPrimitive.Portal>
              <DialogPrimitive.Overlay className="fixed inset-0 z-40 bg-black/50" />
              <DialogPrimitive.Content
                aria-describedby={undefined}
                className="fixed inset-y-0 right-0 z-40 flex w-full flex-col border-l border-border bg-bg shadow-float sm:max-w-[420px]"
              >
                <div className="flex items-center justify-between px-4 py-3">
                  <DialogPrimitive.Title className="text-h2 text-fg">Sources</DialogPrimitive.Title>
                  <DialogPrimitive.Close
                    aria-label="Close sources"
                    className="rounded-md p-1 text-fg-muted hover:bg-surface-hover hover:text-fg"
                  >
                    <X className="size-4" aria-hidden="true" />
                  </DialogPrimitive.Close>
                </div>
                <div className="flex-1 overflow-y-auto px-4 pb-4">{panel}</div>
              </DialogPrimitive.Content>
            </DialogPrimitive.Portal>
          </DialogPrimitive.Root>
        </>
      )}
    </div>
  );
}
