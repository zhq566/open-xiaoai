"""Optional, tool-free title spelling suggestion using the configured chat model."""
import os
import threading


def from_environment(settings):
    key = os.environ.pop('XIAOAI_SPELL_KEY', '')
    base = os.environ.pop('XIAOAI_SPELL_BASE', '')
    if not base or not settings.get('music_model_help') or settings.get('voice_mode', 'local') != 'local':
        return None
    import requests
    lock = threading.Lock()

    def suggest(title):
        if not lock.acquire(blocking=False):
            return ''
        try:
            payload = {'model': settings['model'], 'messages': [
                {'role': 'system', 'content': '只校正中文歌名的同音或近音错字。只返回同字数的一个歌名。不要回答问题，不确定返回空。'},
                {'role': 'user', 'content': title},
            ], 'max_tokens': 48, 'stream': False}
            with requests.Session() as session:
                session.trust_env = False
                headers = {'Authorization': 'Bearer ' + key} if key else {}
                with session.post(base + '/chat/completions', json=payload, headers=headers,
                                  timeout=(1, 3), allow_redirects=False) as response:
                    if response.status_code == 200:
                        return response.json()['choices'][0]['message']['content'].strip()
        except (requests.RequestException, ValueError, KeyError, IndexError, TypeError, AttributeError):
            pass
        finally:
            lock.release()
        return ''
    return suggest
