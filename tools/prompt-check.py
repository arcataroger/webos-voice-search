"""Check what the assistant does with typed requests, using the daemon's own prompt and tools.
Prints, per request, the function it calls or the start of its spoken answer. Every server
message is saved under tools/results/prompt-check-<time>/ (paid API: keep results).
    python tools/prompt-check.py "request one" "request two" ...
Key: GEMINI_API_KEY from ~/.config/lgtv-voice/gemini.env (never stored in the repo).
"""
import asyncio, json, os, sys, time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'service', 'scripts'))
import voiced                                    # the prompt and tools only; nothing runs at import

try:
    import websockets
except ImportError:
    sys.exit('pip install websockets')

KEY = [l.split('=', 1)[1].strip() for l in open(os.path.expanduser('~/.config/lgtv-voice/gemini.env'))
       if l.startswith('GEMINI_API_KEY=')][0]
URL = ('wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.'
       'GenerativeService.BidiGenerateContent?key=' + KEY)
OUT = os.path.join(os.path.dirname(__file__), 'results', 'prompt-check-' + time.strftime('%Y%m%dT%H%M%S'))
os.makedirs(OUT, exist_ok=True)
PROMPT = voiced.ASSISTANT_PROMPT % {'now': time.strftime('%A, %B %d, %Y, %I:%M %p'), 'volume': 'The TV volume is 20.'}
SAMPLE_VIDEO = 'mO0zkzaE748'   # "The History and Evolution of Godzilla", for get_playback_info
PROMPT += '\nOn screen now: YouTube AdFree. YouTube is playing a video, at 3:12 of 54:11.'
PROMPT += voiced.apps_text(['Apple TV', 'HBO Max', 'Netflix', 'Peacock', 'YouTube AdFree'])   # this TV's, 2026-12-08


async def one(i, text):
    msgs = []
    async with websockets.connect(URL, max_size=None) as ws:
        await ws.send(json.dumps({'setup': {'model': voiced.DEFAULTS['live_model'],
                                            'generationConfig': {'responseModalities': ['AUDIO']},
                                            'systemInstruction': {'parts': [{'text': PROMPT}]},
                                            'tools': voiced.ASSISTANT_TOOLS, 'outputAudioTranscription': {}}}))
        said, waiting = '', False
        async for raw in ws:
            m = json.loads(raw)
            msgs.append({k: v for k, v in m.items() if k != 'serverContent'} if 'serverContent' not in m else
                        {'serverContent': {k: v for k, v in m['serverContent'].items() if k != 'modelTurn'}})
            if 'setupComplete' in m:
                await ws.send(json.dumps({'clientContent': {'turns': [{'role': 'user', 'parts': [{'text': text}]}],
                                                            'turnComplete': True}}))
            if 'toolCall' in m:
                fc = m['toolCall']['functionCalls'][0]
                if fc['name'] in voiced.INFO_TOOLS:     # answer it as the daemon would, for a sample video
                    import youtube
                    info = dict({'app': 'YouTube AdFree', 'state': 'playing', 'position': '3:12', 'length': '54:11',
                                 'remaining': '50:59'}, **youtube.video_info(SAMPLE_VIDEO))
                    info['chapters'] = ['%d:%02d %s' % (t // 60, t % 60, c) for t, c in youtube.chapters(SAMPLE_VIDEO)]
                    await ws.send(json.dumps({'toolResponse': {'functionResponses': [
                        {'id': fc.get('id'), 'name': fc['name'], 'response': info}]}}))
                    said = '[%s] ' % fc['name']
                    waiting = True
                    continue
                result = 'CALLS %s %s' % (fc['name'], json.dumps(fc.get('args'))[:120])
                break
            sc = m.get('serverContent') or {}
            said += (sc.get('outputTranscription') or {}).get('text', '')
            if sc.get('modelTurn') or sc.get('outputTranscription'):
                waiting = False
            if sc.get('turnComplete') and waiting:
                continue
            if sc.get('turnComplete'):
                result = 'SAYS  ' + said.strip()[:220]
                break
    json.dump({'request': text, 'result': result, 'messages': msgs}, open(os.path.join(OUT, '%02d.json' % i), 'w'), indent=1)
    print('%-48s %s' % (text[:48], result))


async def main():
    for i, t in enumerate(sys.argv[1:]):
        await one(i, t)

asyncio.run(main())
