import type { Metadata, Viewport } from "next";
import Link from "next/link";
import { Toaster } from "sonner";
import "./globals.css";
import { TopNav } from "@/components/top-nav";

export const metadata: Metadata = {
  title: "ChatGPT 号池管理",
  description: "ChatGPT account pool management dashboard",
};

export const viewport: Viewport = {
  width: "device-width",
  initialScale: 1,
  viewportFit: "cover",
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="zh-CN" suppressHydrationWarning>
      <body
        className="antialiased"
        style={{
          fontFamily:
            '"SF Pro Display","SF Pro Text","PingFang SC","Microsoft YaHei","Helvetica Neue",sans-serif',
        }}
      >
        <Toaster position="top-center" richColors />
        <main className="min-h-screen bg-[radial-gradient(circle_at_top_left,_rgba(255,255,255,0.92),_rgba(245,239,231,0.96)_42%,_rgba(240,235,227,0.99)_100%)] px-2 py-1.5 sm:px-6 sm:py-2 lg:px-8 text-stone-900">
          <div className="mx-auto flex max-w-[1440px] flex-col gap-2 sm:gap-4">
            <TopNav />
            {children}
            <footer className="flex flex-wrap items-center justify-center gap-2 sm:gap-3 py-2 text-[11px] sm:text-xs text-stone-400">
              <Link href="/legal/terms" className="transition hover:text-stone-700">用户协议</Link>
              <span>/</span>
              <Link href="/legal/privacy" className="transition hover:text-stone-700">隐私政策</Link>
              <span>/</span>
              <Link href="/legal/refund" className="transition hover:text-stone-700">退款说明</Link>
            </footer>
          </div>
        </main>
      </body>
    </html>
  );
}
