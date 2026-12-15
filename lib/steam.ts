import { unstable_cache } from 'next/cache';

// Steam 뉴스·상세 정보는 7일 동안 최소 추출 결과만 Data Cache에 보관해 8KB 쓰기 단위를 최소화합니다.
const STEAM_CACHE_REVALIDATE_SECONDS = 604800;

const STEAM_LANG_MAP: Record<string, string> = {
  ko: 'koreana',
  en: 'english',
  ja: 'japanese',
  de: 'german',
  es: 'spanish',
};

export interface SteamNewsItem {
  gid: string;
  title: string;
  url: string;
  date: number;
  is_external_url?: boolean;
  author?: string;
  contents?: string;
  feedlabel?: string;
  feedname?: string;
  feed_type?: number;
  appid?: number;
}

export interface SteamNewsResponse {
  appnews: {
    appid: number;
    newsitems: SteamNewsItem[];
  };
}

const fetchCachedSteamNews = unstable_cache(
  async (appId: number, count: number): Promise<SteamNewsItem[]> => {
    const res = await fetch(
      `https://api.steampowered.com/ISteamNews/GetNewsForApp/v0002/?appid=${appId}&count=${count * 4}&maxlength=300&format=json`,
      {
        // 원본 전체 응답을 Data Cache에 쓰지 않고, 필터링된 최소 공지 항목만 캐시합니다.
        cache: 'no-store',
      }
    );

    if (!res.ok) {
      throw new Error(`Failed to fetch Steam news for app ${appId}: ${res.statusText}`);
    }

    const data = (await res.json()) as SteamNewsResponse;
    const items = data.appnews?.newsitems || [];
    // 공식 Steam 커뮤니티 공지(feed_type === 1) 중 SteamNews.tsx가 실제로 사용하는 4개 필드만 보관합니다.
    return items
      .filter((item) => item.feed_type === 1)
      .slice(0, count)
      .map((item) => ({
        gid: item.gid,
        title: item.title,
        url: item.url,
        date: item.date,
      }));
  },
  ['steam-news-minimal'],
  { revalidate: STEAM_CACHE_REVALIDATE_SECONDS }
);

/** 지정된 Steam 앱의 공식 커뮤니티 공지 최대 count건을 7일 캐시로 조회합니다. */
export async function getSteamNews(appId: number, count: number = 3): Promise<SteamNewsItem[]> {
  try {
    return await fetchCachedSteamNews(appId, count);
  } catch (error) {
    console.error(`Error fetching Steam news for app ${appId}:`, error);
    return [];
  }
}

export function extractSteamAppId(coverUrl: string): number | null {
  if (!coverUrl) return null;
  const match = coverUrl.match(/\/apps\/(\d+)\//);
  return match ? parseInt(match[1], 10) : null;
}

export interface SteamAppDetails {
  pc_requirements?: {
    minimum?: string;
    recommended?: string;
  };
}

const fetchCachedSteamAppDetails = unstable_cache(
  async (appId: number, steamLang: string): Promise<SteamAppDetails | null> => {
    const res = await fetch(
      `https://store.steampowered.com/api/appdetails?appids=${appId}&l=${steamLang}`,
      {
        // 30~120KB 원본 appdetails JSON을 직접 캐시하지 않고 pc_requirements만 추출해 캐시합니다.
        cache: 'no-store',
      }
    );

    if (!res.ok) {
      throw new Error(`Failed to fetch Steam app details for ${appId}: ${res.statusText}`);
    }

    const data = await res.json();
    if (!data[appId]?.success) {
      return null;
    }

    const rawReq = data[appId].data?.pc_requirements;
    const pcRequirements =
      rawReq && !Array.isArray(rawReq) && typeof rawReq === 'object'
        ? {
            ...(typeof rawReq.minimum === 'string' ? { minimum: rawReq.minimum } : {}),
            ...(typeof rawReq.recommended === 'string' ? { recommended: rawReq.recommended } : {}),
          }
        : undefined;

    return { pc_requirements: pcRequirements };
  },
  ['steam-app-details-pc-requirements'],
  { revalidate: STEAM_CACHE_REVALIDATE_SECONDS }
);

/** 지정된 Steam 앱의 PC 시스템 요구 사항(pc_requirements)만 7일 캐시로 조회합니다. */
export async function getSteamAppDetails(appId: number, locale: string = 'en'): Promise<SteamAppDetails | null> {
  const steamLang = STEAM_LANG_MAP[locale] || 'english';
  try {
    return await fetchCachedSteamAppDetails(appId, steamLang);
  } catch (error) {
    console.error(`Error fetching Steam app details for ${appId}:`, error);
    return null;
  }
}

export async function getSteamPlayerCount(appId: number): Promise<number | null> {
  try {
    const res = await fetch(
      `https://api.steampowered.com/ISteamUserStats/GetNumberOfCurrentPlayers/v1/?appid=${appId}`,
      {
        // 이 함수는 ISR 페이지 렌더링에서 호출하지 않는다. 별도 API 응답의 CDN 캐시가
        // 짧은 수명을 관리하므로 Next Data Cache 쓰기를 만들지 않는다.
        cache: 'no-store',
      }
    );

    if (!res.ok) {
      return null;
    }

    const data = await res.json();
    if (data?.response?.result === 1) {
      return data.response.player_count as number;
    }
    return null;
  } catch (error) {
    console.error(`Error fetching Steam player count for ${appId}:`, error);
    return null;
  }
}
