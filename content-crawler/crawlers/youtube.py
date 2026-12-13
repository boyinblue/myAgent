# -*- coding: utf-8 -*-
# 파일 인코딩: UTF-8
"""유튜브 채널 크롤러"""

import os
import feedparser
import requests
import re
import json
from collections import Counter
from typing import List, Dict, Optional
import time

from dotenv import load_dotenv

# .env 파일 로드
load_dotenv()

# 환경 변수에서 설정값 가져오기
GOOGLE_KEY = os.getenv("GOOGLE_API_KEY")

class YouTubeCrawler:
    """유튜브 채널의 영상을 크롤링합니다."""

    def __init__(self, channel_id: Optional[str] = None, channel_url: Optional[str] = None, request_interval: float = 1.0, archive_mgr=None, crawler_version: str = ""):
        """
        Args:
            channel_id: 채널 ID (예: UCxxx...) - 이 방식이 가장 안정적
            channel_url: 채널 URL (예: https://www.youtube.com/@saejinpark4614)
                        channel_id가 없으면 이 URL에서 채널 ID를 추출하려 시도
            request_interval: 요청 간격 (초)
            archive_mgr: 아카이브 관리자 인스턴스
        """
        self.channel_id = channel_id
        self.channel_url = channel_url
        self.request_interval = request_interval
        self.archive_mgr = archive_mgr
        self.crawler_version = crawler_version
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        }

        print(f"[*] YouTubeCrawler 초기화: channel_id={self.channel_id}, channel_url={self.channel_url}")

        # 채널 URL이 주어졌으면 채널 ID 추출 시도
        if not self.channel_id and self.channel_url:
            self.channel_id = self._extract_channel_id_from_url(self.channel_url)

    def _extract_channel_id_from_url(self, url: str) -> Optional[str]:
        """
        유튜브 채널 URL에서 채널 ID를 추출합니다.
        
        지원하는 형식:
        - https://www.youtube.com/@username  (핸들)
        - https://www.youtube.com/c/CustomName (커스텀 URL)
        - https://www.youtube.com/channel/UCxxx... (채널 ID)
        """
        # 이미 채널 ID 형식
        if "channel/" in url:
            match = re.search(r"channel/(UC[a-zA-Z0-9_-]{22})", url)
            if match:
                return match.group(1)

        # 핸들 또는 커스텀 URL에서 채널 ID 추출 (페이지 파싱 필요)
        try:
            print(f"[*] 유튜브 채널 URL에서 채널 ID 추출 중: {url}")
            
            # Accept-Language 헤더 추가 (일부 YouTube 페이지에서 필요)
            headers = self.headers.copy()
            headers["Accept-Language"] = "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7"
            
            resp = requests.get(url, headers=headers, timeout=10, allow_redirects=True)
            resp.raise_for_status()

            # 방법 1: URL에서 직접 channelId 추출 (리디렉션 후)
            if "channel/" in resp.url:
                match = re.search(r"channel/(UC[a-zA-Z0-9_-]{22})", resp.url)
                if match:
                    print(f"[+] URL 리디렉션에서 채널 ID 발견")
                    return match.group(1)
            
            # 방법 2: JSON-LD 스트럭처드 데이터에서 찾기
            match = re.search(r'"@type":"Channel"[^}]*"identifier":"([^"]+)"', resp.text)
            if match:
                channel_id = match.group(1).replace("@", "").strip()
                if channel_id.startswith("UC"):
                    print(f"[+] JSON-LD에서 채널 ID 발견")
                    return channel_id
            
            # 방법 3: channelId: "UCxxx" 형식으로 찾기
            match = re.search(r'"channelId":"(UC[a-zA-Z0-9_-]{22})"', resp.text)
            if match:
                print(f"[+] channelId 필드에서 발견")
                return match.group(1)
            
            # 방법 4: url: "http://www.youtube.com/channel/UCxxx" 형식으로 찾기
            match = re.search(r'"url":"[^"]*channel/(UC[a-zA-Z0-9_-]{22})"', resp.text)
            if match:
                print(f"[+] URL 필드에서 발견")
                return match.group(1)
            
            # 방법 5: ytInitialData에서 깊게 찾기
            match = re.search(r'var ytInitialData = ({.*?});', resp.text, re.DOTALL)
            if match:
                try:
                    data = json.loads(match.group(1))
                    # 재귀적으로 channelId 찾기
                    def find_channel_id(obj):
                        if isinstance(obj, dict):
                            if "channelId" in obj and isinstance(obj["channelId"], str) and obj["channelId"].startswith("UC"):
                                return obj["channelId"]
                            for v in obj.values():
                                result = find_channel_id(v)
                                if result:
                                    return result
                        elif isinstance(obj, list):
                            for item in obj:
                                result = find_channel_id(item)
                                if result:
                                    return result
                        return None
                    
                    channel_id = find_channel_id(data)
                    if channel_id:
                        print(f"[+] ytInitialData에서 채널 ID 발견")
                        return channel_id
                except Exception as e:
                    print(f"[!] ytInitialData 파싱 실패: {e}")
            
            # 방법 6: 전체 텍스트에서 UC로 시작하는 첫 24글자 찾기
            matches = re.findall(r'"(UC[a-zA-Z0-9_-]{22})"', resp.text)
            if matches:
                # 가장 출현 빈도가 높은 것 사용 (대개 채널 ID)
                most_common = Counter(matches).most_common(1)[0][0]
                print(f"[+] 텍스트에서 가장 흔한 ID 선택")
                return most_common

            print(f"[!] HTML에서 채널 ID를 찾을 수 없습니다. (응답 길이: {len(resp.text)} bytes)")
        except Exception as e:
            print(f"[!] 채널 ID 추출 실패: {e}")

        return None

    def fetch_rss(self) -> Optional[feedparser.FeedParserDict]:
        """유튜브 채널의 RSS 피드를 가져옵니다."""
        if not self.channel_id:
            print("[ERROR] 채널 ID가 설정되지 않았습니다.")
            return None

        rss_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={self.channel_id}"
        try:
            print(f"[*] 유튜브 RSS 피드를 가져오는 중... ({rss_url})")
            response = requests.get(rss_url, headers=self.headers, timeout=10)
            response.raise_for_status()
            feed = feedparser.parse(response.content)

            if feed.bozo:
                print(f"[!] RSS 파싱 경고: {feed.bozo_exception}")

            return feed
        except Exception as e:
            print(f"[!] 유튜브 RSS 가져오기 실패: {e}")
            return None

    def append_video(self, videos: List[Dict], title, published, link, video_id, summary, author) -> List[Dict]:
        """영상 정보를 리스트에 추가합니다."""
        video = {
            "title": title,
            "published": published,
            "link": link,
            "video_id": video_id,
            "summary": summary,
            "author": author,
        }
        videos.append(video)
        return videos

    def parse_feed_entries(self, videos, feed: feedparser.FeedParserDict, max_videos: int = None) -> List[Dict]:
        """RSS 피드에서 영상 정보를 추출합니다."""

        if not feed or not feed.entries:
            print("[!] 피드에 항목이 없습니다.")
            return videos

        entries = feed.entries[:max_videos] if max_videos else feed.entries

        for entry in entries:
            # 유튜브 RSS의 항목 분석
            video_url = entry.get("link", "")
            if self.archive_mgr and self.crawler_version and self.archive_mgr.should_skip_crawl(video_url, self.crawler_version):
                continue

            # RSS 링크는 watch?v=ID 또는 shorts/ID 이므로 피드의 yt:videoId 를 먼저 씁니다.
            video_id = entry.get("yt_videoid")
            if not video_id:
                m = re.search(r"(?:v=|/shorts/|youtu\.be/)([A-Za-z0-9_-]{11})", video_url)
                video_id = m.group(1) if m else None

            video = {
                "title": entry.get("title", "제목 없음"),
                "published": entry.get("published", ""),
                "link": video_url,
                "video_id": video_id,
                "summary": entry.get("summary", ""),
                "author": entry.get("author", ""),
            }
            videos = self.append_video(videos, **video)
            time.sleep(self.request_interval * 0.1)  # RSS 파싱은 덜 무거움

        return videos

    def get_latest_videos(self, videos, channel_id, max_results=5):
        # API 엔드포인트 설정
        url = "https://www.googleapis.com/youtube/v3/search"

        params = {
            "key": GOOGLE_KEY,
            "channelId": channel_id,
            "part": "snippet,id",
            "order": "date",       # 최신순 정렬
            "maxResults": max_results,
            "type": "video"        # 플레이리스트 등을 제외하고 영상만 추출
        }

        try:
            response = requests.get(url, params=params)
            response.raise_for_status()  # 4xx, 5xx 에러 시 예외 발생

            data = response.json()
            print(f"[*] API 호출 성공: {len(data.get('items', []))}개의 영상을 찾았습니다.")

            for item in data.get("items", []):
                video_url = f"https://youtu.be/{item['id']['videoId']}"
                if self.archive_mgr and self.crawler_version and self.archive_mgr.should_skip_crawl(video_url, self.crawler_version):
                    continue

                video = {
                    "title": item["snippet"]["title"],
                    "published": item["snippet"]["publishedAt"],
                    "link": video_url,
                    "video_id": item["id"]["videoId"],
                    "summary": item["snippet"].get("description", ""),
                    "author": item["snippet"].get("channelTitle", ""),
                }
                videos = self.append_video(videos, **video)

        except requests.exceptions.HTTPError as e:
            print(f"[!] API 호출 실패: {e}")
            if response.status_code == 403:
                print(">> 힌트: Google Cloud Console에서 'YouTube Data API v3'가 활성화되어 있는지 확인하세요.")

    def crawl(self, max_videos: int = None) -> List[Dict]:
        """
        유튜브 채널을 크롤링합니다.

        Args:
            max_videos: 최대 크롤링 영상 수

        Returns:
            영상 리스트
        """
        print(f"[*] 유튜브 크롤러 시작 (채널 ID: {self.channel_id})")

        if not self.channel_id:
            print("[ERROR] 채널 ID가 없어 크롤링할 수 없습니다.")
            return []

        videos: List[Dict] = []

        # RSS 피드 가져오기
        feed = self.fetch_rss()
        if feed:
            videos = self.parse_feed_entries(videos, feed, max_videos)
            print(f"[+] 총 {len(videos)}개 영상 크롤링 완료")

        self.get_latest_videos(videos, self.channel_id, max_results=max_videos)

        # RSS(watch?v=)와 API(youtu.be/) 결과가 같은 영상을 다른 링크로 담으므로 video_id 기준으로 합칩니다.
        unique: List[Dict] = []
        seen_ids = set()
        for video in videos:
            vid = video.get("video_id") or video.get("link")
            if vid in seen_ids:
                continue
            seen_ids.add(vid)
            unique.append(video)
        return unique
