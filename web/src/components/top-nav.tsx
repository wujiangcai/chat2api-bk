"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { Github } from "lucide-react";
import { usePathname, useRouter } from "next/navigation";

import webConfig from "@/constants/common-env";
import { logout } from "@/lib/api";
import { cn } from "@/lib/utils";
import { clearStoredAuthSession, getStoredAuthSession, type StoredAuthSession } from "@/store/auth";

const adminNavItems = [
  { href: "/image", label: "画图" },
  { href: "/accounts", label: "号池管理" },
  { href: "/image-manager", label: "图片管理" },
  { href: "/logs", label: "日志管理" },
  { href: "/settings", label: "设置" },
];

const userNavItems = [
  { href: "/image", label: "画图" },
  { href: "/redeem", label: "充值" },
  { href: "/support", label: "工单" },
];

export function TopNav() {
  const pathname = usePathname();
  const router = useRouter();
  const [session, setSession] = useState<StoredAuthSession | null | undefined>(undefined);

  useEffect(() => {
    let active = true;

    const load = async () => {
      if (pathname === "/login") {
        if (active) setSession(null);
        return;
      }

      const storedSession = await getStoredAuthSession();
      if (active) setSession(storedSession);
    };

    void load();
    return () => {
      active = false;
    };
  }, [pathname]);

  const handleLogout = async () => {
    try {
      await logout();
    } catch {
      // Local cleanup below still logs the browser out if the API is unreachable.
    }
    await clearStoredAuthSession();
    router.replace("/login");
  };

  if (pathname === "/login" || session === undefined || !session) {
    return null;
  }

  const navItems = session.role === "admin" ? adminNavItems : userNavItems;
  const roleLabel = session.role === "admin" ? "管理员" : "普通用户";
  const identityLabel = session.email || session.name || session.subjectId;
  const quotaLabel = session.role === "user" && session.quotaBalance != null ? `额度 ${session.quotaBalance}` : "";

  return (
    <header className="border-b border-stone-200/60 bg-white/30 backdrop-blur-xs">
      <div className="flex h-11 items-center justify-between px-2 sm:h-12 sm:px-6">
        <div className="flex items-center gap-1.5 sm:gap-3">
          <Link
            href="/image"
            className="py-1 text-[13px] font-bold tracking-tight text-stone-950 transition hover:text-stone-700 sm:text-[15px]"
          >
            chatgpt2api
          </Link>
          <a
            href="https://github.com/basketikun/chatgpt2api"
            target="_blank"
            rel="noreferrer"
            className="hidden items-center gap-1.5 py-1 text-sm text-stone-400 transition hover:text-stone-700 sm:inline-flex"
            aria-label="GitHub repository"
          >
            <Github className="size-4" />
            <span className="hidden md:inline">GitHub</span>
          </a>
        </div>
        <div className="hide-scrollbar flex flex-1 justify-center gap-1.5 overflow-x-auto px-1 sm:gap-8">
          {navItems.map((item) => {
            const active = pathname === item.href;
            return (
              <Link
                key={item.href}
                href={item.href}
                className={cn(
                  "relative whitespace-nowrap px-2 py-1 text-xs font-medium transition sm:px-0 sm:text-[15px]",
                  active ? "font-semibold text-stone-950" : "text-stone-500 hover:text-stone-900",
                )}
              >
                {item.label}
                {active ? <span className="absolute inset-x-0 -bottom-[1px] h-0.5 bg-stone-950" /> : null}
              </Link>
            );
          })}
        </div>
        <div className="flex items-center justify-end gap-1.5 sm:gap-3">
          {identityLabel ? (
            <span
              className="hidden max-w-40 truncate rounded-md bg-stone-100 px-2 py-1 text-[10px] font-medium text-stone-500 md:inline-block sm:text-[11px]"
              title={identityLabel}
            >
              {identityLabel}
            </span>
          ) : null}
          {quotaLabel ? (
            <span className="rounded-md bg-stone-100/90 px-1.5 py-0.5 text-[10px] font-medium text-stone-600 sm:px-2 sm:py-1 sm:text-[11px]">
              {quotaLabel}
            </span>
          ) : null}
          <span className="hidden rounded-md bg-stone-100 px-2 py-1 text-[10px] font-medium text-stone-500 sm:inline-block sm:text-[11px]">
            {roleLabel}
          </span>
          <span className="hidden rounded-md bg-stone-100 px-2 py-1 text-[10px] font-medium text-stone-500 sm:inline-block sm:text-[11px]">
            v{webConfig.appVersion}
          </span>
          <button
            type="button"
            className="px-1 py-1 text-xs text-stone-400 transition hover:text-stone-700 sm:text-sm"
            onClick={() => void handleLogout()}
          >
            退出
          </button>
        </div>
      </div>
    </header>
  );
}
