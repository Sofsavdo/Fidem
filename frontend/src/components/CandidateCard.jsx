import React, { memo, useCallback } from "react";
import { Link } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { Heart, MessageCircle, Lock, MapPin, BadgeCheck, X } from "lucide-react";
import { MatchBadge, OnlineDot } from "@/components/Badges";
import { useApp } from "@/contexts/AppContext";
import { QK } from "@/hooks/queries";
import api from "@/lib/api";
import { photoSrc } from "@/lib/photo";
import PhotoFill from "@/components/PhotoFill";
import { askToRegister, isGuest } from "@/lib/guest";

function CandidateCardInner({ c, onSave, onPass, saved }) {
  const { t, user } = useApp();
  const queryClient = useQueryClient();
  const photoUrl = photoSrc(c.photo_url);
  const guestLocked = !!c.guest_locked;
  const blurred = !c.photo_unlocked && !guestLocked;
  const guest = isGuest(user);

  // Warm the profile-detail query on touch so opening the profile feels instant.
  const prefetchDetail = useCallback(() => {
    queryClient.prefetchQuery({
      queryKey: QK.candidateDetail(c.id),
      queryFn: () => api.get(`/candidates/${c.id}`).then((r) => r.data),
      staleTime: 30_000,
    });
  }, [queryClient, c.id]);

  return (
    <div
      data-testid={`candidate-card-${c.id}`}
      className="bg-card rounded-3xl overflow-hidden shadow-soft hover:shadow-elevated transition-shadow border border-border/60"
    >
      <Link to={`/candidate/${c.id}`} className="block" onPointerDown={prefetchDetail} onMouseEnter={prefetchDetail}>
        <div className="relative aspect-[4/5] overflow-hidden bg-muted">
          {guestLocked ? (
            <div className="absolute inset-0 bg-gradient-to-br from-primary/30 via-secondary/25 to-gold/25 blur-photo" data-testid="guest-locked-photo" />
          ) : (
            <PhotoFill src={photoUrl} className={`transition-all duration-700 ${blurred ? "blur-photo" : ""}`} />
          )}
          <div className="absolute inset-0 bg-gradient-to-t from-black/65 via-black/0 to-black/0" />

          {/* One small match pill — the rest of the badges live in the profile. */}
          {c.match_score != null && (
            <div className="absolute top-3 left-3">
              <MatchBadge score={c.match_score} />
            </div>
          )}

          {guestLocked && (
            <div className="absolute inset-0 flex items-center justify-center pointer-events-none">
              <div className="glass-dark text-white rounded-full px-3 py-1.5 text-xs flex items-center gap-1.5">
                <Lock className="w-3 h-3" /> {t("guest_photo_locked")}
              </div>
            </div>
          )}

          {blurred && (
            <div className="absolute inset-0 flex items-center justify-center pointer-events-none">
              <div className="glass-dark text-white rounded-full px-3 py-1.5 text-xs flex items-center gap-1.5">
                <Lock className="w-3 h-3" /> {t("photo_locked")}
              </div>
            </div>
          )}

          {/* Bottom: name, age, verified tick, online dot and the city - nothing
              else; distance and last-active live on the profile. */}
          <div className="absolute bottom-3 left-3 right-3 text-white">
            <div className="flex items-center gap-1.5 min-w-0">
              <h3 className="font-heading text-xl font-semibold leading-tight truncate">
                {c.name}, {c.age}
              </h3>
              {c.verified_selfie && <BadgeCheck className="w-4 h-4 shrink-0 text-sky-300" title={t("verified")} />}
              <OnlineDot online={c.online} />
            </div>
            <p className="text-xs text-white/85 mt-0.5 flex items-center gap-1 truncate">
              <MapPin className="w-3 h-3 shrink-0" />
              {c.region}
            </p>
          </div>
        </div>
      </Link>

      {/* The whole photo is the link to the profile; the footer only holds the
          three quick actions. Two cards sit side by side on a phone (a card
          is only ~140-160px wide), so the buttons are fixed-size circles
          (38px, the heart 42px) spread with justify-evenly: they can never
          be squeezed into ovals and still fit at 320px. */}
      <div className="px-1.5 py-2.5 flex items-center justify-evenly">
        {onPass && !guest && (
          <button
            data-testid={`candidate-pass-${c.id}`}
            onClick={() => onPass(c)}
            className="w-[38px] h-[38px] shrink-0 rounded-full grid place-items-center border border-border bg-card text-muted-foreground shadow-sm transition active:scale-90 hover:bg-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/40"
            title={t("pass_candidate")}
            aria-label={t("pass_candidate")}
          >
            <X className="w-[18px] h-[18px]" strokeWidth={2.25} />
          </button>
        )}
        <button
          data-testid={`candidate-save-${c.id}`}
          onClick={() => (guest ? askToRegister("like") : onSave?.(c))}
          className={`w-[42px] h-[42px] shrink-0 rounded-full grid place-items-center transition active:scale-90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/40 ${
            saved
              ? "bg-primary text-white shadow-md shadow-primary/30"
              : "border border-primary/30 bg-primary/10 text-primary hover:bg-primary/15"
          }`}
          title={t("like")}
          aria-label={t("like")}
          aria-pressed={!!saved}
        >
          <Heart key={saved ? "on" : "off"} className={`w-5 h-5 ${saved ? "animate-heart-pop" : ""}`} fill={saved ? "currentColor" : "none"} />
        </button>
        <Link
          to={`/chat/${c.id}`}
          onClick={(e) => { if (guest) { e.preventDefault(); askToRegister("write"); } }}
          data-testid={`candidate-message-${c.id}`}
          className="w-[38px] h-[38px] shrink-0 rounded-full grid place-items-center bg-secondary text-white shadow-md shadow-secondary/30 transition active:scale-90 hover:bg-secondary/90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-secondary/40"
          title={t("write")}
          aria-label={t("write")}
        >
          <MessageCircle className="w-[18px] h-[18px]" />
        </Link>
      </div>
    </div>
  );
}

export default memo(CandidateCardInner);
