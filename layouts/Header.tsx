'use client';

import React, { useState } from 'react';
import Link from 'next/link';
import { usePathname, useRouter } from 'next/navigation';
import { Shield, Globe, Menu, X } from 'lucide-react';
import { getCommonDict, getPatcherDict, Locale } from '@/lib/i18n';
import { getPriorityHubNavLabels } from '@/lib/i18n/hubs';
import { PUBLIC_LOCALIZATION_LOCALES } from '@/lib/site';

interface HeaderProps {
  locale: Locale;
}
export default function Header({ locale }: HeaderProps) {
  const t = getCommonDict(locale);
  const pt = getPatcherDict(locale);
  const hubLabels = getPriorityHubNavLabels(locale);
  const pathname = usePathname();
  const router = useRouter();
  const [isLangDropdownOpen, setIsLangDropdownOpen] = useState(false);
  const [isMobileMenuOpen, setIsMobileMenuOpen] = useState(false);
  const trustLinks = {
    ko: { about: '사이트 소개', editorial: '편집 정책', contact: '오류 신고' },
    en: { about: 'About', editorial: 'Editorial Policy', contact: 'Report an Issue' },
    ja: { about: 'サイト紹介', editorial: '編集方針', contact: '問題を報告' },
    de: { about: 'Über uns', editorial: 'Redaktionsrichtlinien', contact: 'Problem melden' },
    es: { about: 'Acerca de', editorial: 'Política Editorial', contact: 'Reportar Problema' },
  }[locale] || { about: 'About', editorial: 'Editorial Policy', contact: 'Report an Issue' };

  const handleLanguageChange = (newLocale: (typeof PUBLIC_LOCALIZATION_LOCALES)[number]) => {
    setIsLangDropdownOpen(false);
    const segments = pathname.split('/');
    if (segments.length > 1) {
      segments[1] = newLocale;
      const newPath = segments.join('/');
      router.push(newPath);
    } else {
      router.push(`/${newLocale}`);
    }
  };

  const getLanguageLabel = (loc: Locale) => {
    switch (loc) {
      case 'ko': return '한국어 (KO)';
      case 'en': return 'English (EN)';
      case 'ja': return '日本語 (JA)';
      case 'de': return 'Deutsch (DE)';
      case 'es': return 'Español (ES)';
      default: return 'English (EN)';
    }
  };

  return (
    <header className="sticky top-0 z-50 glass-panel border-b border-slate-800/80 bg-slate-950/75">
      <div className="max-w-7xl mx-auto px-6 h-16 flex items-center justify-between">
        
        {/* Logo */}
        <Link href={`/${locale}`} prefetch={false} className="flex items-center space-x-3 group">
          <div className="w-9 h-9 rounded-lg bg-gradient-to-br from-cyan-400 to-indigo-500 flex items-center justify-center shadow-lg shadow-cyan-500/20 group-hover:scale-105 transition-transform duration-200">
            <Shield className="w-5 h-5 text-slate-950 stroke-[2.5]" />
          </div>
          <span className="font-bold text-xl tracking-tight bg-clip-text text-transparent bg-gradient-to-r from-white via-slate-100 to-cyan-400">
            LocalPatcher
          </span>
        </Link>

        {/* Desktop Navigation */}
        <nav className="hidden lg:flex items-center gap-4 text-xs font-medium">
          <Link
            href={`/${locale}`}
            prefetch={false}
            className={`${pathname === `/${locale}` || pathname.includes('/patcher') ? 'text-cyan-400 font-semibold' : 'text-slate-400 hover:text-slate-200'} transition-colors duration-200 whitespace-nowrap`}
          >
            {t.backToHome}
          </Link>
          <Link
            href={`/${locale}/popular`}
            prefetch={false}
            className={`${pathname.startsWith(`/${locale}/popular`) ? 'text-cyan-400 font-semibold' : 'text-slate-400 hover:text-slate-200'} transition-colors duration-200 whitespace-nowrap`}
          >
            {hubLabels.popular}
          </Link>
          <Link
            href={`/${locale}/latest`}
            prefetch={false}
            className={`${pathname.startsWith(`/${locale}/latest`) ? 'text-cyan-400 font-semibold' : 'text-slate-400 hover:text-slate-200'} transition-colors duration-200 whitespace-nowrap`}
          >
            {hubLabels.latest}
          </Link>
          <Link
            href={`/${locale}/guides`}
            prefetch={false}
            className={`${pathname.includes('/guides') ? 'text-cyan-400 font-semibold' : 'text-slate-400 hover:text-slate-200'} transition-colors duration-200`}
          >
            {pt.guideTab}
          </Link>
          <Link
            href={`/${locale}/about`}
            prefetch={false}
            className={`${pathname.includes('/about') ? 'text-cyan-400 font-semibold' : 'text-slate-400 hover:text-slate-200'} transition-colors duration-200 whitespace-nowrap`}
          >
            {trustLinks.about}
          </Link>
          <Link href={`/${locale}/editorial-policy`} prefetch={false} className={`${pathname.includes('/editorial-policy') ? 'text-cyan-400 font-semibold' : 'text-slate-400 hover:text-slate-200'} transition-colors duration-200 whitespace-nowrap`}>
            {trustLinks.editorial}
          </Link>
          <Link href={`/${locale}/contact`} prefetch={false} className={`${pathname.includes('/contact') ? 'text-cyan-400 font-semibold' : 'text-slate-400 hover:text-slate-200'} transition-colors duration-200 whitespace-nowrap`}>
            {trustLinks.contact}
          </Link>
        </nav>

        {/* Right Side Menu Buttons */}
        <div className="flex items-center space-x-4">
          
          {/* Language Dropdown */}
          <div className="relative">
            <button 
              onClick={() => setIsLangDropdownOpen(!isLangDropdownOpen)}
              className="flex items-center space-x-1.5 px-3 py-1.5 rounded-lg border border-slate-800 bg-slate-900/60 hover:bg-slate-800/80 text-xs font-medium text-slate-300 transition-all duration-200 focus:outline-none"
            >
              <Globe className="w-3.5 h-3.5 text-slate-400" />
              <span>{getLanguageLabel(locale)}</span>
              <svg className={`w-3 h-3 text-slate-500 transition-transform duration-200 ${isLangDropdownOpen ? 'transform rotate-180' : ''}`} fill="none" stroke="currentColor" viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg">
                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M19 9l-7 7-7-7"></path>
              </svg>
            </button>
            
            {isLangDropdownOpen && (
              <>
                <div className="fixed inset-0 z-10" onClick={() => setIsLangDropdownOpen(false)}></div>
                <div className="absolute right-0 mt-2 w-36 rounded-lg border border-slate-800 bg-slate-900 shadow-xl p-1.5 text-xs text-slate-400 z-20">
                  {PUBLIC_LOCALIZATION_LOCALES.map((loc) => (
                    <button
                      key={loc}
                      onClick={() => handleLanguageChange(loc)}
                      className={`w-full text-left block px-3 py-2 rounded hover:bg-slate-800 hover:text-white transition-colors duration-150 ${locale === loc ? 'text-cyan-400 font-semibold bg-slate-800/40' : ''}`}
                    >
                      {getLanguageLabel(loc).split(' ')[0]}
                    </button>
                  ))}
                </div>
              </>
            )}
          </div>

          {/* Mobile Menu Button */}
          <button 
            onClick={() => setIsMobileMenuOpen(!isMobileMenuOpen)}
            className="lg:hidden p-1.5 rounded-lg border border-slate-800 text-slate-400 hover:text-white transition-all focus:outline-none"
            aria-label={isMobileMenuOpen ? 'Close navigation menu' : 'Open navigation menu'}
            aria-expanded={isMobileMenuOpen}
          >
            {isMobileMenuOpen ? <X className="w-5 h-5" /> : <Menu className="w-5 h-5" />}
          </button>
        </div>
      </div>

      {/* Mobile Navigation Drawer */}
      {isMobileMenuOpen && (
        <div className="lg:hidden border-t border-slate-800 bg-slate-950 px-6 py-4 space-y-4">
          <nav className="flex flex-col space-y-3 text-sm">
            <Link
              href={`/${locale}`}
              prefetch={false}
              onClick={() => setIsMobileMenuOpen(false)}
              className={`${pathname === `/${locale}` || pathname.includes('/patcher') ? 'text-cyan-400 font-semibold' : 'text-slate-400'} transition-colors`}
            >
              {t.backToHome}
            </Link>
            <Link
              href={`/${locale}/popular`}
              prefetch={false}
              onClick={() => setIsMobileMenuOpen(false)}
              className={`${pathname.startsWith(`/${locale}/popular`) ? 'text-cyan-400 font-semibold' : 'text-slate-400'} transition-colors`}
            >
              {hubLabels.popular}
            </Link>
            <Link
              href={`/${locale}/latest`}
              prefetch={false}
              onClick={() => setIsMobileMenuOpen(false)}
              className={`${pathname.startsWith(`/${locale}/latest`) ? 'text-cyan-400 font-semibold' : 'text-slate-400'} transition-colors`}
            >
              {hubLabels.latest}
            </Link>
            <Link
              href={`/${locale}/guides`}
              prefetch={false}
              onClick={() => setIsMobileMenuOpen(false)}
              className="block px-3 py-2 rounded-md text-base font-medium text-slate-300 hover:text-cyan-400 hover:bg-slate-800/50"
            >
              {pt.guideTab}
            </Link>
            <Link
              href={`/${locale}/about`}
              prefetch={false}
              onClick={() => setIsMobileMenuOpen(false)}
              className="text-slate-400 transition-colors"
            >
              {trustLinks.about}
            </Link>
            <Link href={`/${locale}/editorial-policy`} prefetch={false} onClick={() => setIsMobileMenuOpen(false)} className={`${pathname.includes('/editorial-policy') ? 'text-cyan-400 font-semibold' : 'text-slate-400'} transition-colors`}>
              {trustLinks.editorial}
            </Link>
            <Link href={`/${locale}/contact`} prefetch={false} onClick={() => setIsMobileMenuOpen(false)} className={`${pathname.includes('/contact') ? 'text-cyan-400 font-semibold' : 'text-slate-400'} transition-colors`}>
              {trustLinks.contact}
            </Link>
          </nav>
        </div>
      )}
    </header>
  );
}
