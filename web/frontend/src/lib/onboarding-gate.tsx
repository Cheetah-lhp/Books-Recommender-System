import { useNavigate, useRouterState } from "@tanstack/react-router";
import { useEffect, useRef } from "react";

import { useAuth } from "@/lib/auth";
import { useRecommendationProfile } from "@/lib/recommend";

const EXEMPT = ["/recommend", "/login", "/signup"];

export function OnboardingGate() {
  const { user, loading } = useAuth();
  const navigate = useNavigate();
  const pathname = useRouterState({ select: (s) => s.location.pathname });
  const checkedFor = useRef<string | null>(null);
  // Shared query: same cache key as the pages, so no duplicate profile fetch.
  const { data: profile } = useRecommendationProfile(user?.id ?? null);

  useEffect(() => {
    if (loading || !user) return;
    if (EXEMPT.some((p) => pathname === p || pathname.startsWith(`${p}/`))) return;
    if (checkedFor.current === user.id) return;
    if (!profile) return;
    checkedFor.current = user.id;

    const done = Array.isArray(profile.genres) && profile.genres.length > 0;
    // Genres are required; rating books is a soft gate on Discover.
    if (!done) void navigate({ to: "/recommend", replace: true });
  }, [user, loading, pathname, navigate, profile]);

  return null;
}
