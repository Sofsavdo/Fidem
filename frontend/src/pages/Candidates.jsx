import { askToRegister, isGuest } from "@/lib/guest";
import React, { useState, useMemo, useEffect } from "react";
import { Link, useNavigate } from "react-router-dom";
import posthog from "posthog-js";
import api from "@/lib/api";
import CandidateCard from "@/components/CandidateCard";
import { useApp } from "@/contexts/AppContext";
import { purchasePlan } from "@/lib/purchase";
import { X, SlidersHorizontal, MapPin, Lock, Crown, EyeOff } from "lucide-react";
import { toast } from "sonner";
import CountrySelect from "@/components/CountrySelect";
import RegionSelect from "@/components/RegionSelect";
import DistrictSelect from "@/components/DistrictSelect";
import { useCandidates, useSaved, useToggleSave, useDailyPicks, usePassCandidate } from "@/hooks/queries";
import { photoSrc } from "@/lib/photo";
import PhotoFill from "@/components/PhotoFill";
import { MATCH_EVENT } from "@/components/MatchCelebration";
import { tapMedium } from "@/lib/haptics";
import { EmptyState } from "@/components/kit";
import HeroScene from "@/components/HeroScene";
import { useExperiment } from "@/lib/experiments";
import { track } from "@/lib/analytics";

// Every Nth card in the free-tier feed is a plan pitch instead of a
// candidate - frequent enough to be seen, rare enough not to feel spammy.
const PROMO_EVERY = 9;

// Mirrors CandidateCard's exact structure (4:5 image + ~62px footer) so it sits
// in the grid at the same size as a real profile - image open, not blurred.
// kind="plans" pitches the paid tiers; kind="privacy" pitches paid hidden
// mode ("see without being seen") - the feed alternates between the two.
function PlanPromoCard({ kind = "plans" }) {
  const { t, refresh } = useApp();
  const navigate = useNavigate();
  // A/B experiment (PostHog flag "candidates-promo-copy"): does urgency-
  // flavored copy ("online now") convert better than the benefit-flavored
  // default? Falls back to "control" until the flag exists / loads, so the
  // card always renders. The variant rides along on both funnel events.
  const variant = useExperiment("candidates-promo-copy");
  const isPrivacy = kind === "privacy";
  const title = isPrivacy
    ? t("privacy_promo_title")
    : (variant === "urgent" ? t("candidates_promo_title_b") : t("candidates_promo_title"));
  const hint = isPrivacy ? t("privacy_promo_hint") : t("candidates_promo_hint");
  useEffect(() => { posthog.capture("candidates_feed_promo_impression", { variant, kind }); }, [variant, kind]);
  return (
    <button
      type="button"
      data-testid="candidates-promo-card"
      onClick={() => {
        posthog.capture("candidates_feed_promo_click", { variant, kind });
        // Privacy promo opens the privacy center (its per-tier buttons buy
        // directly); the plans promo starts the Premium purchase right away.
        if (isPrivacy) navigate("/privacy-center");
        else purchasePlan("premium", { t, navigate, onPaid: refresh });
      }}
      className="block w-full text-left bg-card rounded-3xl overflow-hidden shadow-soft hover:shadow-elevated transition-shadow border border-gold/40"
    >
      <div className="relative aspect-[4/5] overflow-hidden bg-muted">
        <HeroScene className="absolute inset-0" photo="/promo-hero.jpg" />
        <div className={`absolute inset-0 bg-gradient-to-t ${isPrivacy ? "from-ink/85 via-ink/30 to-ink/10" : "from-black/70 via-black/0 to-black/0"}`} />
        <div className="absolute top-3 left-3 inline-flex items-center gap-1 rounded-full bg-gold text-ink px-2.5 py-1 text-[11px] font-bold">
          {isPrivacy ? <EyeOff className="w-3 h-3" /> : <Crown className="w-3 h-3" />} {isPrivacy ? t("privacy_title") : "Premium"}
        </div>
        <div className="absolute bottom-3 left-3 right-3 text-white">
          <h3 className="font-heading text-lg font-semibold leading-snug">{title}</h3>
          <p className="text-xs text-white/85 mt-0.5">{hint}</p>
        </div>
      </div>
      <div className="px-3 py-2.5 min-h-[62px] flex items-center justify-between gap-2">
        <span className="text-xs font-medium text-primary">{t("plan_choose_cta")} →</span>
        <span className="p-2 rounded-full bg-gold/15 text-gold-dark">{isPrivacy ? <EyeOff className="w-4 h-4" /> : <Crown className="w-4 h-4" />}</span>
      </div>
    </button>
  );
}

function DailyPicksStrip({ t }) {
  const { data: picks = [] } = useDailyPicks();
  if (picks.length === 0) return null;
  return (
    <div className="mb-4" data-testid="daily-picks">
      <p className="text-[11px] uppercase tracking-wider text-muted-foreground font-semibold mb-2 flex items-center gap-1.5">
        ✨ {t("daily_picks_title")}
      </p>
      <div className="grid grid-cols-3 gap-2.5">
        {picks.map((p) => (
          <Link
            key={p.id}
            to={`/candidate/${p.id}`}
            data-testid={`daily-pick-${p.id}`}
            className="min-w-0 rounded-3xl bg-card border border-gold/30 overflow-hidden active:scale-[0.97] transition"
          >
            <div className="relative aspect-[4/5] bg-muted">
              <PhotoFill src={photoSrc(p.photo_url)} />
              <span className="absolute top-1.5 right-1.5 rounded-full bg-gold text-ink text-[10px] font-bold px-1.5 py-0.5">{p.match_score}%</span>
              <div className="absolute inset-x-0 bottom-0 bg-gradient-to-t from-black/70 to-transparent px-2 pb-1.5 pt-5 text-white">
                <p className="text-xs font-semibold truncate">{p.name}, {p.age}</p>
                <p className="text-[10px] text-white/80 truncate">{p.region}</p>
              </div>
            </div>
          </Link>
        ))}
      </div>
    </div>
  );
}

export default function Candidates() {
  const { t, user } = useApp();
  const [showFilter, setShowFilter] = useState(false);
  const [filters, setFilters] = useState({ sort: "match", verified_only: false, financial_only: false });
  const isPaid = ["premium", "vip"].includes(user?.plan);

  const activeCount =
    (filters.sort && filters.sort !== "match" ? 1 : 0) +
    (filters.verified_only ? 1 : 0) +
    (filters.financial_only ? 1 : 0) +
    (filters.country ? 1 : 0) +
    (filters.region ? 1 : 0) +
    (filters.district ? 1 : 0) +
    (filters.age_min || filters.age_max ? 1 : 0);

  const { items, total, isLoading, hasNextPage, isFetchingNextPage, fetchNextPage } = useCandidates(filters);

  // Load the next page as the end of the list scrolls into view (the button
  // below does the same for anyone who can't scroll into it).
  const moreRef = React.useRef(null);
  useEffect(() => {
    const el = moreRef.current;
    if (!el || !hasNextPage || typeof IntersectionObserver === "undefined") return undefined;
    const io = new IntersectionObserver((entries) => {
      if (entries[0]?.isIntersecting && !isFetchingNextPage) fetchNextPage();
    }, { rootMargin: "600px" });
    io.observe(el);
    return () => io.disconnect();
  }, [hasNextPage, isFetchingNextPage, fetchNextPage, items.length]);
  const { data: savedList = [] } = useSaved("mine");
  const savedIds = useMemo(() => new Set(savedList.map((x) => x.id)), [savedList]);

  const toggleSave = useToggleSave();
  const passCandidate = usePassCandidate();
  const onPass = (c) => {
    tapMedium();
    passCandidate.mutate(c.id);
    toast(t("pass_candidate_hint"), { id: "pass" });
  };

  const onSave = (c) => {
    const isSaved = savedIds.has(c.id);
    tapMedium();
    toggleSave.mutate(
      { candidate: c, isSaved },
      {
        onSuccess: (data) => {
          if (isSaved) return;
          track("like_sent", { match: !!data?.mutual_match });
          if (data?.mutual_match) {
            window.dispatchEvent(new CustomEvent(MATCH_EVENT, { detail: c }));
          } else {
            toast.success(t("liked_toast"), { id: "like" });
          }
        },
        onError: () => toast.error(t("error"), { id: "like" }),
      }
    );
  };

  return (
    <div className="px-4 md:px-8 pt-6 pb-4">
      {isGuest(user) && (
        <button data-testid="guest-banner" onClick={() => askToRegister("banner")}
          className="w-full mb-4 rounded-2xl bg-gradient-to-r from-primary/15 to-secondary/15 border border-primary/30 px-4 py-3 text-left">
          <p className="text-sm font-semibold">👀 {t("guest_banner_title")}</p>
          <p className="text-xs text-muted-foreground mt-0.5">{t("guest_banner_desc")} <span className="text-primary font-semibold">{t("reg_sheet_cta")} →</span></p>
        </button>
      )}
      <div className="flex items-center justify-between mb-4">
        <div>
          <h1 className="font-heading text-3xl md:text-4xl font-semibold tracking-tight">{t("candidates")}</h1>
          <p className="text-xs text-muted-foreground mt-0.5">
            {total || items.length} {t("candidates").toLowerCase()}
          </p>
        </div>
        <button
          data-testid="open-filter"
          onClick={() => setShowFilter(true)}
          className="relative inline-flex items-center gap-2 rounded-full bg-card border border-border pl-3.5 pr-4 py-2.5 text-sm font-medium hover:bg-muted transition"
        >
          <SlidersHorizontal className="w-4 h-4" />
          {t("filter")}
          {activeCount > 0 && (
            <span data-testid="filter-count" className="min-w-[18px] h-[18px] px-1 grid place-items-center rounded-full bg-primary text-white text-[10px] font-bold">{activeCount}</span>
          )}
        </button>
      </div>

      {/* Active filter chips */}
      {activeCount > 0 && (
        <div className="flex flex-wrap gap-1.5 mb-3" data-testid="active-filter-chips">
          {filters.sort && filters.sort !== "match" && (
            <span className="inline-flex items-center gap-1 rounded-full bg-primary/10 text-foreground px-2.5 py-1 text-[11px] font-medium">
              {t(`sort_${filters.sort}`)}
              <button onClick={() => setFilters((f) => ({ ...f, sort: "match" }))} className="ml-0.5 hover:opacity-70" data-testid="chip-clear-sort"><X className="w-3 h-3" /></button>
            </span>
          )}
          {filters.verified_only && (
            <span className="inline-flex items-center gap-1 rounded-full bg-primary/10 text-foreground px-2.5 py-1 text-[11px] font-medium">
              ✓ {t("only_verified")}
              <button onClick={() => setFilters((f) => ({ ...f, verified_only: false }))} className="ml-0.5 hover:opacity-70" data-testid="chip-clear-verified"><X className="w-3 h-3" /></button>
            </span>
          )}
          {filters.financial_only && (
            <span className="inline-flex items-center gap-1 rounded-full bg-primary/10 text-foreground px-2.5 py-1 text-[11px] font-medium">
              💎 {t("only_financial")}
              <button onClick={() => setFilters((f) => ({ ...f, financial_only: false }))} className="ml-0.5 hover:opacity-70" data-testid="chip-clear-financial"><X className="w-3 h-3" /></button>
            </span>
          )}
          {filters.country && (
            <span className="inline-flex items-center gap-1 rounded-full bg-primary/10 text-foreground px-2.5 py-1 text-[11px] font-medium">
              <MapPin className="w-3 h-3" /> {filters.country}
              <button onClick={() => setFilters((f) => ({ ...f, country: undefined, region: undefined }))} className="ml-0.5 hover:opacity-70" data-testid="chip-clear-country"><X className="w-3 h-3" /></button>
            </span>
          )}
          {filters.region && (
            <span className="inline-flex items-center gap-1 rounded-full bg-primary/10 text-foreground px-2.5 py-1 text-[11px] font-medium">
              <MapPin className="w-3 h-3" /> {filters.region}
              <button onClick={() => setFilters((f) => ({ ...f, region: undefined }))} className="ml-0.5 hover:opacity-70" data-testid="chip-clear-region"><X className="w-3 h-3" /></button>
            </span>
          )}
          {filters.district && (
            <span className="inline-flex items-center gap-1 rounded-full bg-primary/10 text-foreground px-2.5 py-1 text-[11px] font-medium">
              {filters.district}
              <button onClick={() => setFilters((f) => ({ ...f, district: undefined }))} className="ml-0.5 hover:opacity-70" data-testid="chip-clear-district"><X className="w-3 h-3" /></button>
            </span>
          )}
          {(filters.age_min || filters.age_max) && (
            <span className="inline-flex items-center gap-1 rounded-full bg-primary/10 text-foreground px-2.5 py-1 text-[11px] font-medium">
              {filters.age_min || 18}–{filters.age_max || 80} {t("age").toLowerCase()}
              <button onClick={() => setFilters((f) => ({ ...f, age_min: undefined, age_max: undefined }))} className="ml-0.5 hover:opacity-70" data-testid="chip-clear-age"><X className="w-3 h-3" /></button>
            </span>
          )}
        </div>
      )}

      {/* Bugungi tanlov — the day's 3 best matches, stable all day (server
          caches per calendar day) so opening the app daily becomes a habit. */}
      <DailyPicksStrip t={t} />

      {isLoading ? (
        <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-4 gap-3">
          {[...Array(6)].map((_, i) => (
            <div key={i} className="aspect-[4/5] rounded-3xl bg-muted animate-pulse" />
          ))}
        </div>
      ) : items.length === 0 ? (
        <div data-testid="no-candidates">
          <EmptyState
            icon={<SlidersHorizontal className="w-6 h-6" />}
            title={t("candidates_empty_title")}
            hint={t("candidates_empty_hint")}
            action={
              <button onClick={() => setFilters({ sort: "match" })} className="text-sm font-semibold text-primary">
                {t("reset")}
              </button>
            }
          />
        </div>
      ) : (
        <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-4 gap-3 stagger" data-testid="candidates-grid">
          {items.map((c, idx) => (
            <React.Fragment key={c.id}>
              <CandidateCard c={c} onSave={onSave} onPass={onPass} saved={savedIds.has(c.id)} />
              {!isPaid && (idx + 1) % PROMO_EVERY === 0 && (
                // Alternate the pitch: plans, then privacy, then plans, ...
                <PlanPromoCard key={`promo-${idx}`} kind={((idx + 1) / PROMO_EVERY) % 2 === 0 ? "privacy" : "plans"} />
              )}
            </React.Fragment>
          ))}
        </div>
      )}

      {hasNextPage && items.length > 0 && (
        <div ref={moreRef} className="py-6 text-center" data-testid="candidates-more">
          <button
            onClick={() => fetchNextPage()}
            disabled={isFetchingNextPage}
            className="text-sm font-semibold text-primary disabled:opacity-60"
            data-testid="candidates-more-btn"
          >
            {isFetchingNextPage ? t("loading") : t("candidates_show_more")}
          </button>
        </div>
      )}

      {showFilter && <FilterSheet filters={filters} setFilters={setFilters} onClose={() => setShowFilter(false)} />}
    </div>
  );
}

function FilterSheet({ filters, setFilters, onClose }) {
  const { t, lang, user, refresh } = useApp();
  const navigate = useNavigate();
  const isPaid = ["standard", "premium", "vip"].includes(user?.plan);
  const [local, setLocal] = useState(filters);
  return (
    <div className="fixed inset-0 flex items-end" style={{ zIndex: 10001 }} data-testid="filter-sheet">
      <div className="absolute inset-0 bg-black/40" onClick={onClose} />
      <div
        className="relative w-full max-w-md mx-auto bg-card rounded-t-3xl p-6 max-h-[85vh] overflow-y-auto"
        style={{ paddingBottom: "max(1.5rem, env(safe-area-inset-bottom))" }}
      >
        <div className="flex items-center justify-between mb-4">
          <h3 className="font-heading text-xl font-semibold">{t("filter")}</h3>
          <button data-testid="close-filter" onClick={onClose} className="p-2 rounded-full hover:bg-muted">
            <X className="w-4 h-4" />
          </button>
        </div>
        <div className="space-y-4">
          <div>
            <span className="text-xs uppercase tracking-wider text-muted-foreground">{t("filter_sort_title")}</span>
            <div className="mt-1.5 grid grid-cols-3 gap-2">
              {["match", "active", "new"].map((k) => (
                <button
                  key={k}
                  type="button"
                  data-testid={`sort-${k}`}
                  onClick={() => setLocal({ ...local, sort: k })}
                  className={`rounded-2xl border px-2 py-2.5 text-xs font-medium transition ${
                    (local.sort || "match") === k ? "bg-foreground text-background border-foreground" : "bg-card border-border"
                  }`}
                >
                  {t(`sort_${k}`)}
                </button>
              ))}
            </div>
          </div>
          <div>
            <span className="text-xs uppercase tracking-wider text-muted-foreground">{t("filter_only_title")}</span>
            <div className="mt-1.5 grid grid-cols-2 gap-2">
              <button
                type="button"
                data-testid="sort-verified"
                onClick={() => setLocal({ ...local, verified_only: !local.verified_only })}
                className={`rounded-2xl border px-3 py-2.5 text-xs font-medium transition ${local.verified_only ? "bg-secondary text-white border-secondary" : "bg-card border-border"}`}
              >
                ✓ {t("only_verified")}
              </button>
              <button
                type="button"
                data-testid="sort-financial"
                onClick={() => setLocal({ ...local, financial_only: !local.financial_only })}
                className={`rounded-2xl border px-3 py-2.5 text-xs font-medium transition ${local.financial_only ? "bg-gold text-ink border-gold" : "bg-card border-border"}`}
              >
                💎 {t("only_financial")}
              </button>
            </div>
          </div>
          <label className="block">
            <span className="text-xs uppercase tracking-wider text-muted-foreground flex items-center gap-1.5">
              <MapPin className="w-3.5 h-3.5" /> {t("country")}
            </span>
            <div className="mt-1.5">
              <CountrySelect
                testid="filter-country"
                lang={lang}
                value={local.country || ""}
                onChange={(name) => setLocal({ ...local, country: name || undefined, region: undefined })}
                placeholder={t("select_country") || "Select country"}
              />
            </div>
          </label>
          <label className="block">
            <span className="text-xs uppercase tracking-wider text-muted-foreground flex items-center gap-1.5">
              <MapPin className="w-3.5 h-3.5" /> {t("region")}
            </span>
            <div className="mt-1.5">
              <RegionSelect
                testid="filter-region"
                country={local.country || user?.country || "Uzbekistan"}
                value={local.region || ""}
                onChange={(r) => setLocal({ ...local, region: r || undefined, district: undefined })}
                placeholder={t("select_region") || "Select region"}
              />
            </div>
          </label>
          <label className="block">
            <span className="text-xs uppercase tracking-wider text-muted-foreground flex items-center gap-1.5">
              {t("district")}
              {!isPaid && <Lock className="w-3 h-3" />}
            </span>
            {isPaid ? (
              <div className="mt-1.5">
                <DistrictSelect
                  testid="filter-district"
                  country={local.country || user?.country || "Uzbekistan"}
                  region={local.region}
                  value={local.district || ""}
                  onChange={(d) => setLocal({ ...local, district: d || undefined })}
                  placeholder={t("select_district")}
                  disabledHint={t("select_region")}
                />
              </div>
            ) : (
              <button
                type="button"
                data-testid="filter-district-locked"
                onClick={() => { onClose(); purchasePlan("premium", { t, navigate, onPaid: refresh }); }}
                className="mt-1.5 flex items-center justify-between w-full rounded-2xl border border-dashed border-border bg-muted/30 px-4 py-3 text-sm text-muted-foreground"
              >
                {t("more_filters_premium_hint") || t("upgrade")}
                <Lock className="w-3.5 h-3.5" />
              </button>
            )}
          </label>
          <div className="grid grid-cols-2 gap-3">
            <label className="block">
              <span className="text-xs uppercase tracking-wider text-muted-foreground">{t("age_min")}</span>
              <input data-testid="filter-agemin" type="number" min="18" max="80" className="mt-1.5 w-full rounded-2xl border border-border bg-card px-4 py-3 outline-none focus:border-primary" value={local.age_min || ""} onChange={(e) => setLocal({ ...local, age_min: e.target.value ? +e.target.value : undefined })} />
            </label>
            <label className="block">
              <span className="text-xs uppercase tracking-wider text-muted-foreground">{t("age_max")}</span>
              <input data-testid="filter-agemax" type="number" min="18" max="80" className="mt-1.5 w-full rounded-2xl border border-border bg-card px-4 py-3 outline-none focus:border-primary" value={local.age_max || ""} onChange={(e) => setLocal({ ...local, age_max: e.target.value ? +e.target.value : undefined })} />
            </label>
          </div>
          <div className="flex gap-3 pt-2">
            <button data-testid="filter-reset" onClick={() => { const reset = { sort: "match" }; setLocal(reset); setFilters(reset); onClose(); }} className="flex-1 rounded-2xl border border-border py-3 hover:bg-muted">{t("reset")}</button>
            <button data-testid="filter-apply" onClick={() => { setFilters(local); onClose(); }} className="flex-1 rounded-2xl bg-primary text-white py-3 font-medium">{t("apply")}</button>
          </div>
        </div>
      </div>
    </div>
  );
}
