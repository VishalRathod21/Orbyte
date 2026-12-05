/**
 * The public page (G2.20; redesigned in G3, art-directed in the G3 landing redesign). Reachable
 * without a session at `/` (signed-in visitors are sent to their workspace there) and always at
 * `/home`.
 *
 * Dark and cinematic: one warm light over an architectural horizon, an angled view of the real
 * interface in the hero, a feature band, a flow diagram, the full specimen, the security facts,
 * the software it runs on, and a closing panel.
 *
 * - It calls no API; it only reads the session state the app already has.
 * - Every statement describes something the product does today. No customers, logos, numbers,
 *   prices, certifications, contact details or legal pages are invented. Sample content is
 *   labelled. Third-party names appear only for software Nexus actually runs on, as text.
 * - Motion lives in marketing.css and Reveal.tsx; this file only places content.
 */
import * as DialogPrimitive from "@radix-ui/react-dialog";
import {
  ArrowDown,
  ArrowRight,
  ArrowUp,
  ArrowUpRight,
  BadgeCheck,
  Lock,
  Menu,
  MessageSquareText,
  Moon,
  Network,
  Sun,
  X,
} from "lucide-react";
import { useEffect, useState, type ReactNode } from "react";
import { Link } from "react-router";
import { useSession } from "@/auth/SessionProvider";
import { DemoApprovalNotice } from "@/components/DemoApprovalNotice";
import { cn } from "@/lib/cn";
import { isPublicDemo, PUBLIC_DEMO_ENTRY } from "@/lib/publicDemo";
import { useTheme } from "@/lib/theme";
import "./marketing.css";
import { HeroStage } from "./HeroStage";
import { AerialField } from "./AerialField";
import { AgentRunIllustration } from "./AgentRunIllustration";
import { KnowledgeFlow, NexusMark } from "./illustrations";
import { KnowledgeBasePreview, TrustBadge } from "./ProductPreview";
import { Reveal } from "./Reveal";

export const LANDING_TITLE = "Orbyte — Your Private AI Knowledge Workspace";

const NAV = [
  { href: "#product", label: "Product" },
  { href: "#features", label: "Features" },
  { href: "#how-it-works", label: "How it works" },
  { href: "#security", label: "Security" },
] as const;

const pill = (kind: "primary" | "secondary", size: "md" | "lg" = "md") =>
  cn(
    "mk-cta inline-flex select-none items-center justify-center gap-2 whitespace-nowrap rounded-full font-medium",
    size === "lg" ? "h-12 px-6 text-[15px]" : "h-9 px-4 text-body",
    kind === "primary"
      ? "mk-cta-primary bg-fg text-bg hover:bg-fg/90"
      : "border border-border-strong/60 text-fg hover:border-fg/50 hover:bg-surface-hover/60",
  );

/** Where the calls to action lead: sign-up and sign-in, or the visitor's own workspace. */
function useDestinations() {
  const session = useSession();
  const slug = session.phase === "ready" && session.grant ? session.me?.tenant.slug : undefined;
  return slug
    ? { signedIn: true as const, workspace: `/w/${slug}` }
    : { signedIn: false as const, workspace: null };
}

function PrimaryCta({ size = "md" }: { size?: "md" | "lg" }) {
  const to = useDestinations();
  // The public demo has no sign-up: its entry page (served by the demo's edge, hence a plain
  // link and a full page load) gives each visitor a temporary read-only account.
  if (!to.signedIn && isPublicDemo()) {
    return (
      <a href={PUBLIC_DEMO_ENTRY} className={pill("primary", size)}>
        Try the read-only demo
        <ArrowRight className="mk-arrow size-4" aria-hidden="true" />
      </a>
    );
  }
  return (
    <Link to={to.signedIn ? to.workspace : "/signup"} className={pill("primary", size)}>
      {to.signedIn ? "Open workspace" : "Get started"}
      <ArrowRight className="mk-arrow size-4" aria-hidden="true" />
    </Link>
  );
}

function SignInLink({ className }: { className: string }) {
  const to = useDestinations();
  return to.signedIn || isPublicDemo() ? null : (
    <Link to="/login" className={className}>
      Sign in
    </Link>
  );
}

function ThemeToggle({ className }: { className?: string }) {
  const { resolved, setPreference } = useTheme();
  const next = resolved === "dark" ? "light" : "dark";
  return (
    <button
      type="button"
      onClick={() => setPreference(next)}
      aria-label={`Switch to ${next} theme`}
      className={cn(
        "inline-flex size-9 items-center justify-center rounded-full text-fg-muted transition-colors hover:bg-surface-hover hover:text-fg",
        className,
      )}
    >
      {resolved === "dark" ? (
        <Sun className="size-[18px]" aria-hidden="true" />
      ) : (
        <Moon className="size-[18px]" aria-hidden="true" />
      )}
    </button>
  );
}

/** The brand: the orbital mark and the name set wide. */
function Wordmark() {
  return (
    <span className="inline-flex items-center gap-2.5">
      <NexusMark className="h-[22px] w-auto text-fg" />
      <span className="text-[15px] font-semibold uppercase tracking-[0.32em] text-fg">Orbyte</span>
    </span>
  );
}

const frame = "mx-auto w-full max-w-[1280px] px-5 sm:px-8 lg:px-12";

function SiteHeader() {
  const [open, setOpen] = useState(false);
  const [scrolled, setScrolled] = useState(false);
  useEffect(() => {
    const onScroll = () => setScrolled(window.scrollY > 8);
    onScroll();
    window.addEventListener("scroll", onScroll, { passive: true });
    return () => window.removeEventListener("scroll", onScroll);
  }, []);
  return (
    <header
      className={cn(
        "sticky top-0 z-40 border-b transition-colors duration-200",
        scrolled ? "border-border bg-bg/85 backdrop-blur" : "border-transparent",
      )}
    >
      <div
        className={cn(
          frame,
          "grid h-[72px] grid-cols-[1fr_auto] items-center lg:grid-cols-[1fr_auto_1fr]",
        )}
      >
        <Link to="/home" aria-label="Orbyte home" className="justify-self-start rounded">
          <Wordmark />
        </Link>
        <nav aria-label="Main" className="hidden lg:block">
          <ul className="flex items-center gap-9">
            {NAV.map((item) => (
              <li key={item.href}>
                <a href={item.href} className="mk-link text-body text-fg-muted hover:text-fg">
                  {item.label}
                </a>
              </li>
            ))}
          </ul>
        </nav>
        <div className="hidden items-center gap-3 justify-self-end lg:flex">
          <ThemeToggle />
          <SignInLink className="mk-link mx-2 text-body text-fg-muted hover:text-fg" />
          <PrimaryCta />
        </div>

        <DialogPrimitive.Root open={open} onOpenChange={setOpen}>
          <DialogPrimitive.Trigger
            aria-label="Open menu"
            className="inline-flex size-10 items-center justify-center justify-self-end rounded text-fg hover:bg-surface-hover lg:hidden"
          >
            <Menu className="size-5" aria-hidden="true" />
          </DialogPrimitive.Trigger>
          <DialogPrimitive.Portal>
            <DialogPrimitive.Overlay className="mk-overlay fixed inset-0 z-50 bg-black/70" />
            <DialogPrimitive.Content
              aria-describedby={undefined}
              className="mk-menu fixed inset-0 z-50 flex flex-col bg-bg px-5 pb-8 pt-3"
            >
              <div className="flex h-12 items-center justify-between">
                <DialogPrimitive.Title asChild>
                  <span>
                    <Wordmark />
                    <span className="sr-only"> menu</span>
                  </span>
                </DialogPrimitive.Title>
                <div className="flex items-center gap-1">
                  <ThemeToggle />
                  <DialogPrimitive.Close
                    aria-label="Close menu"
                    className="inline-flex size-10 items-center justify-center rounded text-fg hover:bg-surface-hover"
                  >
                    <X className="size-5" aria-hidden="true" />
                  </DialogPrimitive.Close>
                </div>
              </div>
              <nav aria-label="Main" className="mt-10 flex-1">
                <ul className="flex flex-col border-t border-border">
                  {NAV.map((item) => (
                    <li key={item.href} className="border-b border-border">
                      <a
                        href={item.href}
                        onClick={() => setOpen(false)}
                        className="block py-5 text-[28px] font-semibold tracking-[-0.03em] text-fg"
                      >
                        {item.label}
                      </a>
                    </li>
                  ))}
                </ul>
              </nav>
              <div className="flex flex-col gap-3">
                <PrimaryCta size="lg" />
                <SignInLink className={pill("secondary", "lg")} />
              </div>
            </DialogPrimitive.Content>
          </DialogPrimitive.Portal>
        </DialogPrimitive.Root>
      </div>
    </header>
  );
}

/** The orange mono label that opens a section. */
function Eyebrow({ children }: { children: ReactNode }) {
  return <p className="label text-accent">{children}</p>;
}

const AGENT_POINTS = [
  {
    title: "A timeline for every run",
    body: "Searches, tool calls, refusals and the answer, in order, with how long each took.",
  },
  {
    title: "People approve the risky calls",
    body: "A tool marked as needing approval pauses the run until someone with approval rights decides.",
  },
  {
    title: "Answers keep their sources",
    body: "A finished run stores its answer with the passages it cited, never more than that.",
  },
];

const FEATURES = [
  {
    icon: Lock,
    title: "Private by design",
    body: "Runs on infrastructure you control, with models running locally by default.",
  },
  {
    icon: MessageSquareText,
    title: "Answers, not links",
    body: "Ask in plain language and get a written answer, drawn only from the passages Orbyte retrieved.",
  },
  {
    icon: Network,
    title: "Connected knowledge",
    body: "Your team's Markdown and text files become one body of knowledge you can question.",
  },
  {
    icon: BadgeCheck,
    title: "Evidence-backed",
    body: "Every claim cites the passage it came from. When nothing supports an answer, Orbyte says so.",
  },
] as const;

const STAGES = [
  {
    title: "Internal documents",
    body: "Upload Markdown and plain-text files to the Knowledge Base. Each one is screened as it arrives.",
  },
  {
    title: "Knowledge processing",
    body: "Files are split into passages and indexed by an embedding model that runs on your own hardware.",
  },
  {
    title: "Intelligent retrieval",
    body: "A question is matched against every passage in the workspace, and the closest ones are retrieved.",
  },
  {
    title: "Evidence-backed answers",
    body: "The model writes the answer from those passages alone.",
  },
] as const;

const OUTCOMES = [
  {
    dot: "bg-success",
    name: "Answered",
    body: "Written from the retrieved passages, with each source shown.",
  },
  {
    dot: "bg-warning",
    name: "Not enough evidence",
    body: "Related passages exist, but they don't answer the question. No answer is shown.",
  },
  {
    dot: "bg-neutral",
    name: "No relevant documents",
    body: "Nothing in the workspace matched. Orbyte says so instead of guessing.",
  },
] as const;

const SECURITY_SPEC: ReadonlyArray<readonly [string, string]> = [
  [
    "Workspace isolation",
    "Documents, questions and settings belong to one workspace, enforced in the application and again in the database.",
  ],
  [
    "Roles",
    "Owner, admin, developer, member and viewer. People see and do only what their role allows.",
  ],
  [
    "Sign-in",
    "Short-lived access tokens kept in memory and a rotating HttpOnly session cookie. A password change signs out your other sessions.",
  ],
  ["API keys", "Shown once, limited to a role, optionally expiring, revocable at any time."],
  ["Inference", "Local by default. External model providers stay off unless a workspace opts in."],
];

const TRUST = [
  { level: "Clean", effect: "Passed screening at upload. Retrieved." },
  { level: "Flagged", effect: "Reads like instructions to the assistant. Marked in answers." },
  { level: "Approved", effect: "Reviewed by an owner or admin. Retrieved." },
  { level: "Quarantined", effect: "Kept in the workspace, never retrieved." },
] as const;

const RUNS_ON = [
  { name: "Ollama", role: "Local models" },
  { name: "PostgreSQL", role: "Database" },
  { name: "Qdrant", role: "Vector search" },
  { name: "FastEmbed", role: "Embeddings" },
  { name: "Groq", role: "Optional provider" },
  { name: "Gemini", role: "Optional provider" },
] as const;

export function LandingPage() {
  useEffect(() => {
    const previous = document.title;
    document.title = LANDING_TITLE;
    return () => {
      document.title = previous;
    };
  }, []);

  return (
    <div className="mk-page relative min-h-full bg-bg text-fg">
      <a
        href="#main"
        className="sr-only z-[70] rounded bg-accent px-3 py-2 text-accent-fg focus:not-sr-only focus:fixed focus:left-4 focus:top-4"
      >
        Skip to main content
      </a>
      {/* The hero's light starts behind the header, so the two read as one space. */}
      <div aria-hidden="true" className="mk-hero-bg">
        <div className="mk-hero-lines" />
      </div>
      <SiteHeader />

      <main id="main" tabIndex={-1} className="relative focus:outline-none">
        {/* ---------------------------------------------------------------- hero */}
        <section aria-labelledby="hero-title" className="relative overflow-x-clip">
          <AerialField variant="hero" />
          <div
            className={cn(
              frame,
              "relative grid gap-y-10 pb-16 pt-10 sm:gap-y-14 sm:pt-14",
              "min-[1280px]:grid-cols-[minmax(0,1fr)_minmax(0,1.12fr)] min-[1280px]:items-center min-[1280px]:gap-x-12 min-[1280px]:pb-24 min-[1280px]:pt-16",
            )}
          >
            <div className="relative z-[1]">
              <Reveal index={0}>
                <p className="mk-eyebrow">
                  <span aria-hidden="true" className="size-1.5 rounded-full bg-accent" />
                  Private AI knowledge workspace
                </p>
              </Reveal>
              <h1 id="hero-title" className="mk-h1 mt-7 text-fg">
                {/* The space keeps the accessible name one sentence across the two lines. */}
                <span className="block">Answers grounded</span>{" "}
                <span className="block text-accent">in your knowledge.</span>
              </h1>
              <Reveal
                as="p"
                index={1}
                className="mt-5 max-w-[44ch] text-[17px] leading-[27px] text-fg-muted sm:mt-7 sm:text-lead"
              >
                Bring your team&apos;s documents into one private workspace. Ask questions, explore
                relevant sources, and get answers grounded in the evidence.
              </Reveal>
              <Reveal index={2} className="mt-7 flex flex-wrap items-center gap-3 sm:mt-9">
                <PrimaryCta size="lg" />
                <a href="#product" className={pill("secondary", "lg")}>
                  Explore the product
                  <ArrowDown className="size-4" aria-hidden="true" />
                </a>
              </Reveal>
            </div>

            <Reveal index={2} className="mk-stage-wrap">
              <HeroStage />
            </Reveal>
          </div>
        </section>

        {/* ---------------------------------------------------------------- features */}
        <section id="features" aria-label="Features" className="relative">
          <div className={frame}>
            <ul className="mk-features grid border-y border-border sm:grid-cols-2 lg:grid-cols-4">
              {FEATURES.map((feature, i) => (
                <Reveal
                  as="li"
                  key={feature.title}
                  index={i}
                  className="mk-feature group py-9 lg:py-11"
                >
                  <feature.icon
                    className="size-6 text-accent transition-transform duration-300 group-hover:-translate-y-0.5"
                    strokeWidth={1.6}
                    aria-hidden="true"
                  />
                  <h3 className="mt-6 text-[17px] font-semibold tracking-[-0.01em] text-fg">
                    {feature.title}
                  </h3>
                  <p className="mt-2 max-w-[34ch] text-[15px] leading-6 text-fg-muted">
                    {feature.body}
                  </p>
                </Reveal>
              ))}
            </ul>
          </div>
        </section>

        {/* ---------------------------------------------------------------- how it works */}
        <section id="how-it-works" aria-labelledby="how-title" className="mk-grid-bg relative">
          <div className={cn(frame, "relative py-24 sm:py-32")}>
            <div className="grid gap-x-12 gap-y-14 min-[1200px]:grid-cols-12 min-[1200px]:items-center">
              <Reveal className="min-[1200px]:col-span-5">
                <Eyebrow>How Orbyte works</Eyebrow>
                <h2 id="how-title" className="mt-6 max-w-[16ch] text-display-md text-fg">
                  From your documents to answers you can check.
                </h2>
                <p className="mt-6 max-w-[44ch] text-[17px] leading-7 text-fg-muted">
                  Orbyte reads what your team has written, finds the passages that answer a
                  question, and shows exactly where each part of the answer came from.
                </p>
                <a href="#product" className={cn(pill("secondary"), "mt-8")}>
                  See an answer
                  <ArrowRight className="mk-arrow size-4" aria-hidden="true" />
                </a>
              </Reveal>
              <Reveal index={1} className="min-[1200px]:col-span-7 min-[1200px]:justify-self-end">
                <KnowledgeFlow />
              </Reveal>
            </div>

            <ol className="mt-20 grid border-t border-border sm:grid-cols-2 lg:grid-cols-4">
              {STAGES.map((stage, i) => (
                <Reveal
                  as="li"
                  key={stage.title}
                  index={i}
                  className="border-b border-border py-7 sm:pr-8 lg:border-b-0"
                >
                  <span className="label text-accent" aria-hidden="true">
                    0{i + 1}
                  </span>
                  <h3 className="mt-3 text-[17px] font-semibold tracking-[-0.01em] text-fg">
                    {stage.title}
                  </h3>
                  <p className="mt-2 max-w-[36ch] text-[15px] leading-6 text-fg-muted">
                    {stage.body}
                  </p>
                </Reveal>
              ))}
            </ol>
          </div>
        </section>

        {/* ---------------------------------------------------------------- product */}
        <section
          id="product"
          aria-labelledby="product-title"
          className="relative border-t border-border"
        >
          <div aria-hidden="true" className="mk-product-light" />
          <div className={cn(frame, "relative py-24 sm:py-32")}>
            <Reveal className="mx-auto max-w-[760px] text-center">
              <Eyebrow>The product</Eyebrow>
              <h2 id="product-title" className="mt-6 text-display-md text-fg">
                Every document accounted for.
              </h2>
              <p className="mx-auto mt-6 max-w-[54ch] text-[17px] leading-7 text-fg-muted">
                Bring your team&apos;s documents together in one searchable workspace, with clear
                processing status and visibility into what is ready, flagged, or needs review.
              </p>
            </Reveal>

            <div className="mt-16 grid grid-cols-[minmax(0,1fr)] gap-x-12 gap-y-14 lg:grid-cols-12">
              <Reveal className="lg:col-span-7">
                <KnowledgeBasePreview />
              </Reveal>
              <Reveal index={1} className="lg:col-span-5">
                <p className="label">When the documents don&apos;t hold the answer</p>
                <ul className="mt-4 border-t border-border">
                  {OUTCOMES.map((outcome) => (
                    <li key={outcome.name} className="border-b border-border py-5">
                      <h3 className="flex items-center gap-3 text-[17px] font-semibold text-fg">
                        <span
                          aria-hidden="true"
                          className={cn("size-2 rounded-full", outcome.dot)}
                        />
                        {outcome.name}
                      </h3>
                      <p className="mt-1.5 pl-5 text-[15px] leading-6 text-fg-muted">
                        {outcome.body}
                      </p>
                    </li>
                  ))}
                </ul>
              </Reveal>
            </div>
          </div>
        </section>

        {/* ---------------------------------------------------------------- agents */}
        <section
          id="agents"
          aria-labelledby="agents-title"
          className="relative border-t border-border"
        >
          <div
            className={cn(
              frame,
              "grid grid-cols-[minmax(0,1fr)] items-center gap-x-16 gap-y-14 py-24 sm:py-32 lg:grid-cols-12",
            )}
          >
            <Reveal className="lg:col-span-5">
              <Eyebrow>Agents</Eyebrow>
              <h2 id="agents-title" className="mt-6 max-w-[14ch] text-display-md text-fg">
                Agents that show their work.
              </h2>
              <p className="mt-6 max-w-[44ch] text-[17px] leading-7 text-fg-muted">
                An agent searches your documents and, where an owner has registered tools, calls
                them. Every step is recorded, and a tool call that needs approval waits for a
                person.
              </p>
              <ul className="mt-10 border-t border-border">
                {AGENT_POINTS.map((point) => (
                  <li key={point.title} className="border-b border-border py-4">
                    <p className="text-[16px] font-semibold text-fg">{point.title}</p>
                    <p className="mt-1 text-[15px] leading-6 text-fg-muted">{point.body}</p>
                  </li>
                ))}
              </ul>
              <DemoApprovalNotice className="mt-8" />
            </Reveal>
            <Reveal index={1} className="lg:col-span-7">
              <AgentRunIllustration />
            </Reveal>
          </div>
        </section>

        {/* ---------------------------------------------------------------- security */}
        <section
          id="security"
          aria-labelledby="security-title"
          className="relative border-t border-border"
        >
          <div className={cn(frame, "grid gap-x-16 gap-y-14 py-24 sm:py-32 lg:grid-cols-12")}>
            <Reveal className="lg:col-span-5">
              <Eyebrow>Security</Eyebrow>
              <h2 id="security-title" className="mt-6 max-w-[13ch] text-display-md text-fg">
                Built so your knowledge stays yours.
              </h2>
              <p className="mt-6 max-w-[44ch] text-[17px] leading-7 text-fg-muted">
                Orbyte is software you run yourself. It holds no compliance certification, and how
                secure a deployment is also depends on how it is hosted and operated.
              </p>
              <p className="label mt-12">Document trust</p>
              <ul className="mt-4 border-t border-border">
                {TRUST.map((row) => (
                  <li
                    key={row.level}
                    className="grid grid-cols-[7.5rem_minmax(0,1fr)] items-baseline gap-4 border-b border-border py-3.5"
                  >
                    <span>
                      <TrustBadge level={row.level} />
                    </span>
                    <span className="text-[15px] leading-6 text-fg-muted">{row.effect}</span>
                  </li>
                ))}
              </ul>
            </Reveal>
            <dl className="flex flex-col border-t border-border lg:col-span-7 lg:mt-14">
              {SECURITY_SPEC.map(([term, detail], i) => (
                <Reveal
                  key={term}
                  index={i % 4}
                  className="grid gap-x-8 gap-y-1.5 border-b border-border py-6 sm:grid-cols-[11rem_minmax(0,1fr)]"
                >
                  <dt className="label pt-1">{term}</dt>
                  <dd className="text-[16px] leading-7 text-fg">{detail}</dd>
                </Reveal>
              ))}
            </dl>
          </div>
        </section>

        {/* ---------------------------------------------------------------- runs on */}
        <section id="integrations" aria-labelledby="runs-title" className="relative">
          <div className={cn(frame, "pb-24 sm:pb-32")}>
            <div className="flex items-center gap-6">
              <span aria-hidden="true" className="h-px flex-1 bg-border" />
              <h2 id="runs-title" className="label text-fg-muted">
                Runs on software you control
              </h2>
              <span aria-hidden="true" className="h-px flex-1 bg-border" />
            </div>
            <ul className="mt-12 grid grid-cols-2 gap-y-10 sm:grid-cols-3 lg:grid-cols-6">
              {RUNS_ON.map((item, i) => (
                <Reveal as="li" key={item.name} index={i} className="text-center">
                  <span className="mk-runs block text-[22px] font-semibold tracking-[-0.03em]">
                    {item.name}
                  </span>
                  <span className="label mt-1.5 block">{item.role}</span>
                </Reveal>
              ))}
            </ul>
            <p className="mt-12 text-center text-small text-fg-subtle">
              Optional providers are off unless a workspace opts in. Nothing leaves your
              infrastructure by default.
            </p>
          </div>
        </section>

        {/* ---------------------------------------------------------------- close */}
        <section aria-labelledby="cta-title" className="relative">
          <div className={cn(frame, "pb-24 sm:pb-32")}>
            <Reveal className="mk-close relative overflow-hidden rounded-[20px] border border-border">
              <div aria-hidden="true" className="mk-close-light" />
              <AerialField variant="close" />
              <div className="relative max-w-[560px] px-7 py-14 sm:px-12 sm:py-20">
                <Eyebrow>Ready to get started?</Eyebrow>
                <h2 id="cta-title" className="mt-5 text-display-md text-fg">
                  Experience Orbyte today.
                </h2>
                <p className="mt-5 max-w-[40ch] text-[17px] leading-7 text-fg-muted">
                  Unlock the full potential of your organization&apos;s knowledge.
                </p>
                <div className="mt-9 flex flex-wrap items-center gap-3">
                  <PrimaryCta size="lg" />
                  <SignInLink className={pill("secondary", "lg")} />
                </div>
              </div>
              <p
                aria-hidden="true"
                className="mk-close-tag absolute bottom-12 right-12 hidden items-start gap-4 text-[22px] font-medium leading-8 tracking-[-0.02em] text-fg lg:flex"
              >
                <span className="mt-4 h-px w-8 bg-accent" />
                <span>
                  Smarter knowledge.
                  <br />A more informed team.
                </span>
              </p>
            </Reveal>
          </div>
        </section>
      </main>

      <footer className="border-t border-border">
        <div className={cn(frame, "grid gap-12 py-14 md:grid-cols-12 md:items-start")}>
          <div className="md:col-span-5">
            <Wordmark />
            <p className="mt-4 max-w-[36ch] text-body text-fg-muted">
              Your private AI knowledge workspace. Evidence-backed answers from your own documents.
            </p>
          </div>
          <nav aria-label="Footer" className="grid grid-cols-2 gap-8 md:col-span-5">
            <div>
              <p className="label">Product</p>
              <ul className="mt-4 flex flex-col gap-3">
                {NAV.map((item) => (
                  <li key={item.href}>
                    <a href={item.href} className="mk-link text-body text-fg-muted hover:text-fg">
                      {item.label}
                    </a>
                  </li>
                ))}
              </ul>
            </div>
            <div>
              <p className="label">Account</p>
              <ul className="mt-4 flex flex-col gap-3">
                <FooterAccountLinks />
              </ul>
            </div>
          </nav>
          <div className="flex items-center gap-2 md:col-span-2 md:justify-self-end">
            <ThemeToggle />
            <a
              href="#main"
              className="inline-flex size-9 items-center justify-center rounded-full text-fg-muted transition-colors hover:bg-surface-hover hover:text-fg"
            >
              <ArrowUp className="size-[18px]" aria-hidden="true" />
              <span className="sr-only">Back to top</span>
            </a>
          </div>
        </div>
        <div className={cn(frame, "border-t border-border py-6")}>
          <p className="label normal-case tracking-normal">
            Workspaces, documents and answers shown on this page are sample data.
          </p>
        </div>
      </footer>
    </div>
  );
}

function FooterAccountLinks() {
  const to = useDestinations();
  const link = "mk-link inline-flex items-center gap-1 text-body text-fg-muted hover:text-fg";
  return to.signedIn ? (
    <li>
      <Link to={to.workspace} className={link}>
        Open workspace
        <ArrowUpRight className="size-3.5" aria-hidden="true" />
      </Link>
    </li>
  ) : isPublicDemo() ? (
    <li>
      <a href={PUBLIC_DEMO_ENTRY} className={link}>
        Try the read-only demo
      </a>
    </li>
  ) : (
    <>
      <li>
        <Link to="/login" className={link}>
          Sign in
        </Link>
      </li>
      <li>
        <Link to="/signup" className={link}>
          Get started
        </Link>
      </li>
    </>
  );
}
