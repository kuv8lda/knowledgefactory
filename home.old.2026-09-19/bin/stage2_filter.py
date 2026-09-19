#!/usr/bin/env python3
"""Stage 2 sentient filter: batch LLM classification of channels/videos."""
import json, re, sys, time
from pathlib import Path
from collections import defaultdict

sys.path.insert(0, str(Path(__file__).resolve().parent))
from config import call_llm

BASE = Path(__file__).resolve().parent.parent / ".hermes" / "sources"
PLAYLIST = Path("/tmp/watch_later_account2.json")
PROGRESS = BASE / "stage2_progress.json"

ACTIONABLE_RU = [
    'как ', 'как:', 'как.', 'метод', 'алгоритм', 'система', 'инструкция',
    'пошагово', 'пошагов', 'шаги', 'шаг за шагом', 'руководство',
    'практика', 'упражнение', 'тренировка', 'техника', 'прием',
    'с нуля', 'с нул', 'за 30', 'за 21', 'за 7', 'за 14',
    'что делать', 'как начать', 'как перестать', 'как стать',
    'начни', 'начинаем', 'начните', 'построй', 'построить',
    'измени', 'изменить', 'прекрати', 'прекратить', 'начни делать',
    'почему ', 'почему:', 'почему.', 'научно', 'наука', 'психология',
    'мозг', 'психика', 'когнитив', 'бихевиор', 'механизм', 'принцип',
    'модель', 'теория', 'концепция', 'подход', 'стратегия', 'стратегич',
    'философия', 'мышление', 'размышлен',
    'история ', 'история:', 'кейс', 'опыт', 'результат', 'результаты',
    'преображение', 'трансформация', 'путь', 'дорожная карта',
    'саморазвитие', 'самостоятельно', 'эффективность', 'продуктивность',
    'здоровье', 'здоровый', 'фитнес', 'дисциплина', 'привычка', 'привычки',
    'мотивация', 'мотивац', 'успех', 'успешн', 'личностный рост',
    'цель', 'цели', 'фокус', 'внимание', 'память', 'обучение',
    'образование', 'учиться', 'учеба', 'знания', 'книги', 'книга', 'чтение',
    'общение', 'социал', 'коммуникац', 'отношения', 'отношен', 'любовь',
    'дружба', 'свидан', 'знакомств', 'созависим', 'границы'
]

ACTIONABLE_EN = [
    'how to', 'how:', 'method', 'algorithm', 'system', 'framework',
    'step by step', 'steps to', 'guide', 'tutorial', 'technique',
    'practice', 'exercise', 'training', 'strategy', 'plan',
    'in 30 days', 'in 21 days', 'from scratch', 'start today',
    'what to do', 'how to start', 'how to stop', 'how to become',
    'build', 'create', 'change', 'stop', 'start',
    'why we', 'why you', 'psychology', 'science of', 'brain',
    'cognitive', 'behavioral', 'mechanism', 'bias',
    'model', 'theory', 'concept', 'approach', 'model of',
    'philosophy', 'mindset', 'thinking',
    'case study', 'experiment', 'experience', 'journey', 'results',
    'transformation', 'roadmap', 'how i ',
    'self-improvement', 'self improvement', 'personal development',
    'productivity', 'health', 'fitness', 'discipline', 'habits',
    'motivation', 'success', 'goal', 'focus', 'memory',
    'learning', 'education', 'books', 'reading',
    'communication', 'relationship', 'love', 'dating', 'friendship',
    'social skills', 'boundaries', 'attachment'
]

def keyword_fallback_channel(name, titles):
    text = (name + ' ' + ' '.join(titles)).lower()
    score = sum(1 for kw in ACTIONABLE_RU + ACTIONABLE_EN if kw in text)
    return score >= 2

def keyword_fallback_video(title):
    text = title.lower()
    score = sum(1 for kw in ACTIONABLE_RU + ACTIONABLE_EN if kw in text)
    return score >= 2

def load_progress():
    if PROGRESS.exists():
        try:
            return json.loads(PROGRESS.read_text())
        except Exception:
            pass
    return {}

def save_progress(data):
    PROGRESS.write_text(json.dumps(data, ensure_ascii=False, indent=2))

def extract_json_array(text):
    text = text.strip()
    if text.startswith('[') and text.endswith(']'):
        try:
            return json.loads(text)
        except Exception:
            pass
    match = re.search(r'\[.*\]', text, re.DOTALL)
    if match:
        try:
            return json.loads(match.group(0))
        except Exception:
            pass
    return None

def parse_decision(text):
    if not text:
        return []
    data = extract_json_array(text)
    if isinstance(data, list):
        return data
    return []

def build_channel_prompt(batch, lookup):
    lines = []
    for i, url in enumerate(batch):
        name, titles = lookup.get(url, ('Unknown', []))
        title_str = '\n'.join([f'  - {t}' for t in titles[:5]])
        lines.append(f'{i+1}. {name}\n{title_str}')
    content = '\n\n'.join(lines)
    return f"""You are a strict content curator. Evaluate whether each YouTube channel can help someone improve their life within 30 days. Reject entertainment, clickbait, and low-effort content.

For each channel, output ONLY a JSON array in this exact format:
[{{"url":"<channel_url>","decision":"ACCEPTED|REVIEW_REQUIRED|REJECTED","reason":"<brief>"}}]

Channels:
{content}

IMPORTANT: Output ONLY the JSON array. No explanations, no markdown, no extra text."""

def build_video_prompt(batch):
    lines = []
    for i, url in enumerate(batch):
        title = batch_meta.get(url, '')
        lines.append(f'{i+1}. {title}\n   {url}')
    content = '\n\n'.join(lines)
    return f"""You are a strict content curator. Evaluate whether each video can help someone improve their life within 30 days. Reject entertainment, clickbait, and low-effort content.

For each video, output ONLY a JSON array in this exact format:
[{{"url":"<video_url>","decision":"ACCEPTED|REVIEW_REQUIRED|REJECTED","reason":"<brief>"}}]

Videos:
{content}

IMPORTANT: Output ONLY the JSON array. No explanations, no markdown, no extra text."""

print('Loading playlist snapshot...', flush=True)
with open(PLAYLIST) as f:
    videos = [json.loads(line) for line in f if line.strip()]

channel_lookup = {}
for v in videos:
    cid = v.get('channel_id')
    if cid:
        channel_lookup[v.get('channel_url', f'https://www.youtube.com/channel/{cid}')] = (
            v.get('channel', 'Unknown'),
            [v.get('title', '') for v in videos if v.get('channel_id') == cid][:5]
        )

print(f'Loaded {len(videos)} videos, {len(channel_lookup)} channels', flush=True)

with open(BASE / 'declined_channels.txt') as f:
    declined_channels = [line.strip() for line in f if line.strip()]
with open(BASE / 'links.txt') as f:
    links = [line.strip() for line in f if line.strip()]

print(f'Channels to filter: {len(declined_channels)}', flush=True)
print(f'Videos to filter: {len(links)}', flush=True)

channel_urls = [u for u in links if '/channel/' in u or '/@' in u]
video_urls = [u for u in links if '/watch' in u]
print(f'Channel URLs in links: {len(channel_urls)}', flush=True)
print(f'Video URLs in links: {len(video_urls)}', flush=True)

BATCH_SIZE = 50
progress = load_progress()
processed_channels = set(progress.get('processed_channels', []))
processed_videos = set(progress.get('processed_videos', []))

accepted_channels = set(progress.get('accepted_channels', []))
review_channels = set(progress.get('review_channels', []))
rejected_channels = set(progress.get('rejected_channels', []))

accepted_videos = set(progress.get('accepted_videos', []))
review_videos = set(progress.get('review_videos', []))
rejected_videos = set(progress.get('rejected_videos', []))

print('\n=== FILTERING CHANNELS ===', flush=True)
for i in range(0, len(declined_channels), BATCH_SIZE):
    batch = [u for u in declined_channels[i:i+BATCH_SIZE] if u not in processed_channels]
    if not batch:
        continue
    print(f'Processing channels {i+1}-{min(i+BATCH_SIZE, len(declined_channels))} of {len(declined_channels)}...', flush=True)

    prompt = build_channel_prompt(batch, channel_lookup)
    try:
        response = call_llm(prompt, temperature=0.3, max_tokens=2000)
        results = parse_decision(response)

        if not results:
            results = []
            for url in batch:
                name, titles = channel_lookup.get(url, ('Unknown', []))
                decision = 'ACCEPTED' if keyword_fallback_channel(name, titles) else 'REJECTED'
                results.append({'url': url, 'decision': decision, 'reason': 'keyword fallback'})

        for item in results:
            url = item.get('url', '')
            decision = item.get('decision', 'REJECTED').upper()
            if decision == 'ACCEPTED':
                accepted_channels.add(url)
            elif decision == 'REVIEW_REQUIRED':
                review_channels.add(url)
            else:
                rejected_channels.add(url)
            processed_channels.add(url)

        counts = {d: sum(1 for x in results if x.get('decision','').upper() == d) for d in ['ACCEPTED','REVIEW_REQUIRED','REJECTED']}
        print(f"  -> accepted: {counts['ACCEPTED']}, review: {counts['REVIEW_REQUIRED']}, rejected: {counts['REJECTED']}", flush=True)

        save_progress({
            'processed_channels': list(processed_channels),
            'accepted_channels': list(accepted_channels),
            'review_channels': list(review_channels),
            'rejected_channels': list(rejected_channels),
            'processed_videos': list(processed_videos),
            'accepted_videos': list(accepted_videos),
            'review_videos': list(review_videos),
            'rejected_videos': list(rejected_videos),
        })
    except Exception as e:
        print(f'  -> ERROR: {e}', flush=True)
        for url in batch:
            rejected_channels.add(url)
            processed_channels.add(url)

print(f'\nChannel results: {len(accepted_channels)} accepted, {len(review_channels)} review, {len(rejected_channels)} rejected', flush=True)

print('\n=== FILTERING VIDEOS ===', flush=True)
batch_meta = {}
for i in range(0, len(video_urls), BATCH_SIZE):
    batch = [u for u in video_urls[i:i+BATCH_SIZE] if u not in processed_videos]
    if not batch:
        continue
    print(f'Processing videos {i+1}-{min(i+BATCH_SIZE, len(video_urls))} of {len(video_urls)}...', flush=True)

    batch_meta = {}
    for url in batch:
        title = ''
        for v in videos:
            if v.get('url') == url:
                title = v.get('title', '')
                break
        batch_meta[url] = title

    prompt = build_video_prompt(batch)
    try:
        response = call_llm(prompt, temperature=0.3, max_tokens=2000)
        results = parse_decision(response)

        if not results:
            results = []
            for url in batch:
                title = batch_meta.get(url, '')
                decision = 'ACCEPTED' if keyword_fallback_video(title) else 'REJECTED'
                results.append({'url': url, 'decision': decision, 'reason': 'keyword fallback'})

        for item in results:
            url = item.get('url', '')
            decision = item.get('decision', 'REJECTED').upper()
            if decision == 'ACCEPTED':
                accepted_videos.add(url)
            elif decision == 'REVIEW_REQUIRED':
                review_videos.add(url)
            else:
                rejected_videos.add(url)
            processed_videos.add(url)

        counts = {d: sum(1 for x in results if x.get('decision','').upper() == d) for d in ['ACCEPTED','REVIEW_REQUIRED','REJECTED']}
        print(f"  -> accepted: {counts['ACCEPTED']}, review: {counts['REVIEW_REQUIRED']}, rejected: {counts['REJECTED']}", flush=True)

        save_progress({
            'processed_channels': list(processed_channels),
            'accepted_channels': list(accepted_channels),
            'review_channels': list(review_channels),
            'rejected_channels': list(rejected_channels),
            'processed_videos': list(processed_videos),
            'accepted_videos': list(accepted_videos),
            'review_videos': list(review_videos),
            'rejected_videos': list(rejected_videos),
        })
    except Exception as e:
        print(f'  -> ERROR: {e}', flush=True)
        for url in batch:
            rejected_videos.add(url)
            processed_videos.add(url)

print(f'\nVideo results: {len(accepted_videos)} accepted, {len(review_videos)} review, {len(rejected_videos)} rejected', flush=True)

print('\n=== WRITING OUTPUT FILES ===', flush=True)
with open(BASE / 'subscribed_channels.txt', 'w') as f:
    f.write('\n'.join(sorted(accepted_channels)) + '\n')

with open(BASE / 'accepted_videos.txt', 'w') as f:
    f.write('\n'.join(sorted(accepted_videos)) + '\n')

with open(BASE / 'links.txt', 'w') as f:
    f.write('\n'.join(sorted(rejected_videos | review_videos)) + '\n')

with open(BASE / 'declined_channels.txt', 'w') as f:
    f.write('\n'.join(sorted(rejected_channels | review_channels)) + '\n')

print(f'subscribed_channels.txt: {len(accepted_channels)} channels', flush=True)
print(f'accepted_videos.txt: {len(accepted_videos)} videos', flush=True)
print(f'links.txt: {len(rejected_videos | review_videos)} videos (declined/review)', flush=True)
print(f'declined_channels.txt: {len(rejected_channels | review_channels)} channels', flush=True)
print('\nDone. No data deleted.', flush=True)
