import os
import re
import html
import shutil
import hashlib
import requests
import urllib3
from urllib.parse import urljoin, urlparse
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import base64
import mimetypes
import concurrent.futures
import threading
import time
import random

# Suppress SSL warnings
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


def robust_rmtree(path, max_retries=10, delay=1.0):
    """Robustly remove a directory, handling Windows access errors"""
    if not os.path.exists(path):
        return

    def on_error(func, fpath, exc_info):
        import stat
        if not os.access(fpath, os.W_OK):
            os.chmod(fpath, stat.S_IWRITE)
            try:
                func(fpath)
            except Exception:
                pass

    for i in range(max_retries):
        try:
            import gc
            gc.collect()
            shutil.rmtree(path, onerror=on_error)
            if not os.path.exists(path):
                return
        except Exception as e:
            if i == max_retries - 1:
                print(f"⚠️ Erro ao remover {path} após {max_retries} tentativas: {e}")
            else:
                sleep_time = delay * (1.5 ** i) + random.uniform(0, 0.5)
                time.sleep(sleep_time)


def sanitize_filename(name, max_length=200):
    """Sanitize filename to be safe for Windows and limit length"""
    name = re.sub(r'[<>:"/\\|?*]', '_', name)
    name = "".join(c for c in name if c.isprintable())
    if len(name) > max_length:
        base, ext = os.path.splitext(name)
        hash_suffix = hashlib.md5(base.encode()).hexdigest()[:8]
        allowed_len = max_length - len(ext) - 9
        name = f"{base[:allowed_len]}_{hash_suffix}{ext}"
    return name


class WebsiteDownloader:
    def __init__(self, url, output_dir, log_callback=None):
        self.url = url
        self.output_dir = output_dir
        self.assets_dir = os.path.join(output_dir, 'assets')
        self.resource_cache = {}   # url -> data_uri
        self.network_resources = {}  # url -> {'body': bytes, 'content_type': str}
        self.base_url = url
        self.session = None
        self.log_callback = log_callback or (lambda msg: print(msg))
        self.dynamic_css = ""
        self._lock = threading.Lock()
        self.max_captured_resource_bytes = 25 * 1024 * 1024
        self.max_parallel_downloads = 10
        self.request_timeout = (10, 30)
        self.browser_launch_timeout_ms = 20000

        if os.path.exists(output_dir):
            robust_rmtree(output_dir)
        os.makedirs(output_dir, exist_ok=True)

    # ── Logging ─────────────────────────────────────────────────────────
    def log(self, message):
        try:
            self.log_callback(message)
        except Exception:
            pass

    def _log_progress(self, current, total, message):
        total = max(total, 1)
        self.log(f"[{current}/{total}] {message}")

    def _close_session(self):
        if self.session is not None:
            try:
                self.session.close()
            except Exception:
                pass
            finally:
                self.session = None

    def _create_session(self):
        session = requests.Session()
        retry = Retry(
            total=2,
            connect=2,
            read=2,
            backoff_factor=0.3,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=("GET", "HEAD"),
            raise_on_status=False,
        )
        adapter = HTTPAdapter(
            max_retries=retry,
            pool_connections=self.max_parallel_downloads,
            pool_maxsize=self.max_parallel_downloads * 2,
        )
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        return session

    def _normalize_url(self, url, base=None):
        if not url:
            return url
        absolute = urljoin(base or self.base_url, url)
        parsed = urlparse(absolute)
        normalized = parsed._replace(fragment='').geturl()
        return normalized

    def _remember_network_resource(self, url, data, request_url=None):
        normalized_url = self._normalize_url(url)
        normalized_request_url = self._normalize_url(request_url) if request_url else None
        with self._lock:
            self.network_resources[normalized_url] = data
            if normalized_request_url and normalized_request_url != normalized_url:
                self.network_resources[normalized_request_url] = data

    def _should_capture_response(self, response):
        try:
            resource_type = response.request.resource_type
            if resource_type in {'media', 'eventsource', 'websocket'}:
                return False

            content_type = response.headers.get('content-type', '').split(';')[0].strip().lower()
            if not content_type:
                return resource_type in {'document', 'stylesheet', 'script', 'image', 'font'}

            allowed_prefixes = (
                'text/',
                'application/javascript',
                'application/x-javascript',
                'application/json',
                'application/xml',
                'image/',
                'font/',
            )
            return content_type.startswith(allowed_prefixes)
        except Exception:
            return False

    # ── Helpers ─────────────────────────────────────────────────────────
    def _get_extension(self, url, content_type=''):
        parsed = urlparse(url)
        _, ext = os.path.splitext(parsed.path)
        if ext and len(ext) <= 6:
            return ext
        if content_type:
            mime = content_type.split(';')[0].strip()
            guessed = mimetypes.guess_extension(mime)
            if guessed:
                return guessed
        return ''

    def _save_resource(self, url, content, content_type=''):
        """Convert content to a base64 data-URI and cache it (thread-safe)."""
        url = self._normalize_url(url)
        # Check cache without lock first (fast path – harmless race)
        if url in self.resource_cache:
            return self.resource_cache[url]

        if not content:
            return None

        mime = content_type.split(';')[0].strip() if content_type else ''
        if not mime:
            ext = self._get_extension(url)
            mime = mimetypes.types_map.get(ext, 'application/octet-stream')

        content_bytes = content.encode('utf-8') if isinstance(content, str) else content
        b64 = base64.b64encode(content_bytes).decode('ascii')
        data_uri = f"data:{mime};base64,{b64}"

        with self._lock:
            self.resource_cache[url] = data_uri
        return data_uri

    def _download_asset(self, url):
        """Download a single asset. Safe to call from any thread."""
        if not url or url.startswith(('data:', 'blob:', '#', 'javascript:')):
            return None
        url = self._normalize_url(url)

        # Already cached?
        if url in self.resource_cache:
            return self.resource_cache[url]

        # Already captured by network listener?
        res = self.network_resources.get(url)
        if res:
            return self._save_resource(url, res['body'], res.get('content_type', ''))

        # Fallback HTTP download
        try:
            if self.session is None:
                return None
            resp = self.session.get(url, timeout=self.request_timeout, verify=False)
            if resp.status_code == 200:
                ct = resp.headers.get('content-type', '')
                return self._save_resource(url, resp.content, ct)
        except Exception:
            pass
        return None

    def _get_resource(self, url, base=None):
        """Resolve *url* to a data-URI (from cache or download)."""
        if not url or url.startswith(('data:', 'blob:', '#', 'javascript:')):
            return url
        abs_url = self._normalize_url(url, base)
        cached = self.resource_cache.get(abs_url)
        if cached:
            return cached
        return self._download_asset(abs_url) or url

    def _bulk_download(self, urls):
        """Download many URLs in parallel using a thread pool."""
        if not urls:
            return
        unique = {
            self._normalize_url(u) for u in urls
            if u and not u.startswith(('data:', 'blob:', '#', 'javascript:'))
        }
        unique -= set(self.resource_cache.keys())
        unique -= set(self.network_resources.keys())
        if not unique:
            return
        self.log(f"⚡ Baixando {len(unique)} assets em paralelo...")
        try:
            pool = concurrent.futures.ThreadPoolExecutor(max_workers=self.max_parallel_downloads)
        except RuntimeError:
            self.log("Interrompendo download de assets: runtime em encerramento.")
            return

        futures = {}
        try:
            for url in unique:
                futures[pool.submit(self._download_asset, url)] = url
        except RuntimeError:
            self.log("Interrompendo fila de assets: runtime em encerramento.")
            pool.shutdown(wait=False, cancel_futures=True)
            return
        try:
            for future in concurrent.futures.as_completed(futures, timeout=60):
                try:
                    future.result()
                except Exception:
                    pass
        except concurrent.futures.TimeoutError:
            self.log("Alguns assets demoraram demais e foram ignorados.")
        finally:
            for future in futures:
                if not future.done():
                    future.cancel()
            pool.shutdown(wait=False, cancel_futures=True)

    # ── CSS rewriting ───────────────────────────────────────────────────
    def _rewrite_css_urls(self, css_content, css_url):
        """Rewrite url() and @import in CSS to data-URIs."""
        def import_replacer(match):
            url = match.group(1) or match.group(2) or match.group(3)
            if not url or url.startswith('data:'):
                return match.group(0)
            abs_url = urljoin(css_url, url)
            local = self._get_resource(abs_url)
            if local and local.startswith('data:'):
                return f'@import "{local}";'
            return match.group(0)

        css_content = re.sub(
            r'@import\s+(?:"([^"]+)"|\'([^\']+)\'|url\(\s*["\']?([^"\'\)]+)["\']?\s*\))\s*;?',
            import_replacer, css_content
        )

        def url_replacer(match):
            raw = match.group(1).strip()
            if raw.startswith(("'", '"')) and raw.endswith(("'", '"')):
                raw = raw[1:-1]
            if not raw or raw.startswith('data:'):
                return match.group(0)
            abs_url = urljoin(css_url, raw)
            local = self._get_resource(abs_url)
            if local and local.startswith('data:'):
                return f'url("{local}")'
            return match.group(0)

        return re.sub(r'url\(\s*([^)]+)\s*\)', url_replacer, css_content)

    # ── Iframe extraction ───────────────────────────────────────────────
    def _extract_iframe_content(self, page):
        """If the real page lives inside an iframe, extract it."""
        # srcdoc
        el = page.query_selector('iframe[srcdoc]')
        if el:
            srcdoc = el.get_attribute('srcdoc')
            if srcdoc:
                self.log("🔍 Detectado iframe com srcdoc – extraindo conteúdo real...")
                return html.unescape(srcdoc), True

        # Preview iframes (Webflow, Aura, etc.)
        for sel in ('iframe[class*="preview"]', 'iframe[id*="preview"]',
                    '#preview-iframe', '.preview-frame iframe'):
            if page.query_selector(sel):
                for frame in page.frames:
                    if frame != page.main_frame and frame.url not in ('', 'about:blank'):
                        try:
                            c = frame.content()
                            if len(c) > 500:
                                self.base_url = frame.url
                                return c, True
                        except Exception:
                            pass

        # about:srcdoc frames
        for frame in page.frames:
            if frame != page.main_frame:
                try:
                    if frame.url == 'about:srcdoc':
                        c = frame.content()
                        if len(c) > 1000:
                            return c, True
                except Exception:
                    pass

        return None, False

    # ── Page scrolling ──────────────────────────────────────────────────
    def _scroll_page(self, page):
        """Scroll the whole page so lazy-loaded assets get requested."""
        try:
            page.evaluate("""() => {
                if (window.lenis) try { window.lenis.destroy(); } catch(e) {}
                if (window.locomotiveScroll) try { window.locomotiveScroll.destroy(); } catch(e) {}
                document.documentElement.style.scrollBehavior = 'auto';
                document.body.style.scrollBehavior = 'auto';
                if (getComputedStyle(document.body).overflow === 'hidden')
                    document.body.style.overflow = 'auto';
                if (getComputedStyle(document.documentElement).overflow === 'hidden')
                    document.documentElement.style.overflow = 'auto';
            }""")

            total = page.evaluate(
                "Math.max(document.body.scrollHeight, document.documentElement.scrollHeight)")
            vh = page.evaluate("window.innerHeight")

            pos = 0
            max_iters = 30          # hard cap to avoid infinite loops
            iters = 0
            while pos < total and iters < max_iters:
                page.evaluate(f"""(p) => {{
                    window.scrollTo(0, p);
                    document.documentElement.scrollTop = p;
                    document.body.scrollTop = p;
                }}""", pos)
                page.wait_for_timeout(500)
                pos += vh
                iters += 1
                new_total = page.evaluate(
                    "Math.max(document.body.scrollHeight, document.documentElement.scrollHeight)")
                if new_total > total:
                    total = new_total

            # Scroll back
            page.evaluate("window.scrollTo(0,0)")
            page.wait_for_timeout(800)
        except Exception as e:
            self.log(f"⚠️ Erro no scroll: {e}")

    # ── Scroll-blocking fixes ───────────────────────────────────────────
    def _fix_scroll_blocking(self, soup):
        """Inject CSS/HTML fixes so the saved file is scrollable offline."""
        # Strip Lenis / Locomotive classes from html & body
        block_keywords = ('lenis', 'overflow-hidden', 'no-scroll', 'scroll-lock',
                          'has-scroll-smooth', 'has-scroll-init', 'locomotive')
        for tag in soup.find_all(['html', 'body']):
            cls = tag.get('class', [])
            if isinstance(cls, str):
                cls = cls.split()
            cleaned = [c for c in cls if not any(k in c.lower() for k in block_keywords)]
            if cleaned != cls:
                tag['class'] = cleaned

        # Remove overflow:hidden from inline styles
        for elem in soup.find_all(attrs={'style': True}):
            s = elem['style']
            if 'overflow' in s.lower() and 'hidden' in s.lower():
                elem['style'] = re.sub(r'overflow\s*:\s*hidden\s*;?', '', s, flags=re.IGNORECASE)

        # Remove scroll-library data attributes
        for elem in soup.find_all(True):
            for attr in list(elem.attrs.keys()):
                if any(k in attr.lower() for k in ('scroll', 'lenis')):
                    if attr.startswith('data-'):
                        del elem[attr]

        # Inject override CSS
        fix_css = r"""
        /* ── Offline scroll fixes ── */
        html, body {
            overflow: auto !important;
            overflow-x: hidden !important;
            height: auto !important;
            min-height: 100% !important;
            scroll-behavior: auto !important;
            opacity: 1 !important;
            visibility: visible !important;
        }
        body, .wrapper, main, #__next, #app, .page, .content {
            opacity: 1 !important; visibility: visible !important; transform: none !important;
        }
        .loader, .preloader, .loading, [class*="loader"], [class*="preloader"] {
            display: none !important;
        }
        [data-scroll-container], .lenis-wrapper, .lenis-content {
            overflow: visible !important; height: auto !important;
        }
        .opacity-0 { opacity: 1 !important; }
        .translate-y-full, .-translate-y-full { transform: none !important; }
        main, #__next, #__nuxt, #app { overflow: visible !important; height: auto !important; }
        """
        head = soup.find('head')
        if head:
            st = soup.new_tag('style')
            st['data-scroll-fix'] = 'true'
            st.string = fix_css
            head.append(st)

        # Remove Lenis / Locomotive script tags
        removed = 0
        for script in soup.find_all('script'):
            src = script.get('src', '') or ''
            txt = script.string or ''
            if any(k in src.lower() for k in ('lenis', 'locomotive', 'smooth-scroll')):
                script.decompose(); removed += 1
            elif any(k in txt.lower() for k in ('new lenis', 'new locomotivescroll')):
                script.decompose(); removed += 1
        if removed:
            self.log(f"   ✅ Removidos {removed} scripts de smooth scroll")

    # ── Framework detection & cleanup ───────────────────────────────────
    def _detect_nextjs(self, soup):
        for s in soup.find_all('script'):
            sid = s.get('id', '')
            txt = s.string or ''
            if '__NEXT_DATA__' in sid or '__NEXT_DATA__' in txt or 'self.__next' in txt:
                return True
            src = s.get('src', '')
            if '_next/' in src:
                return True
        for lnk in soup.find_all('link', href=True):
            if '_next/' in lnk['href']:
                return True
        return False

    def _clean_framework_scripts(self, soup):
        """Remove framework hydration scripts that break offline viewing."""
        is_gatsby = soup.find(id='___gatsby') is not None
        is_next = soup.find(id='__next') is not None or self._detect_nextjs(soup)
        is_nuxt = soup.find(id='__nuxt') is not None

        if not (is_gatsby or is_next or is_nuxt):
            return

        name = 'Gatsby' if is_gatsby else ('Next.js' if is_next else 'Nuxt')
        self.log(f"🛡️ Detectado {name} – limpando scripts do framework...")

        safe = ('google', 'analytics', 'gtm', 'gtag', 'facebook', 'pixel',
                'elfsight', 'hubspot', 'intercom', 'crisp', 'hotjar',
                'clarity', 'segment', 'mixpanel', 'adobe', 'privacy')
        removed = 0
        for script in list(soup.find_all('script')):
            src = script.get('src', '')
            txt = script.string or ''
            sid = script.get('id', '')
            if any(k in src.lower() for k in safe):
                continue
            kill = False
            if is_next:
                if '__NEXT_DATA__' in sid or '__NEXT_DATA__' in txt or 'self.__next' in txt:
                    kill = True
                if '_next/static/chunks/main' in src or '_next/static/chunks/webpack' in src:
                    kill = True
            if is_gatsby and ('GATSBY' in txt or 'webpack-runtime' in src):
                kill = True
            if is_nuxt and ('__NUXT__' in txt or '_nuxt/entries' in src):
                kill = True
            if kill:
                script.decompose(); removed += 1

        # Remove framework preloads
        lr = 0
        for lnk in list(soup.find_all('link', rel=True)):
            rels = lnk['rel'] if isinstance(lnk['rel'], list) else [lnk['rel']]
            if any(r in rels for r in ('preload', 'prefetch', 'modulepreload')):
                href = lnk.get('href', '')
                if '_next/static' in href or '_nuxt/' in href:
                    lnk.decompose(); lr += 1
        self.log(f"   ✅ Removidos {removed} scripts e {lr} preloads do framework")

    # ── srcset helper ───────────────────────────────────────────────────
    def _process_srcset(self, srcset, base=None):
        if not srcset:
            return srcset
        parts = []
        for chunk in srcset.split(','):
            chunk = chunk.strip()
            if not chunk:
                continue
            tokens = chunk.split()
            url = tokens[0]
            desc = ' '.join(tokens[1:]) if len(tokens) > 1 else ''
            if url.startswith('data:'):
                parts.append(chunk)
                continue
            local = self._get_resource(url, base)
            parts.append(f"{local} {desc}".strip())
        return ', '.join(parts) if parts else srcset

    def _collect_asset_urls(self, soup):
        asset_urls = set()

        for elem in soup.find_all(['img', 'source', 'video', 'audio', 'picture', 'input']):
            for attr in ('src', 'data-src', 'data-original', 'data-lazy-src',
                         'data-url', 'data-image', 'data-bg', 'poster'):
                val = elem.get(attr)
                if val and not val.startswith(('data:', 'blob:', '#')):
                    asset_urls.add(urljoin(self.base_url, val))
            for attr in ('srcset', 'data-srcset'):
                ss = elem.get(attr)
                if ss:
                    for part in ss.split(','):
                        tok = part.strip().split()
                        if tok:
                            asset_urls.add(urljoin(self.base_url, tok[0]))

        for script in soup.find_all('script', src=True):
            asset_urls.add(urljoin(self.base_url, script['src']))

        for link in soup.find_all('link', href=True):
            asset_urls.add(urljoin(self.base_url, link['href']))

        for elem in soup.find_all(attrs={'data-background': True}):
            bg = elem['data-background']
            if bg and not bg.startswith('data:'):
                asset_urls.add(urljoin(self.base_url, bg))

        for meta in soup.find_all('meta', attrs={'content': True}):
            prop = meta.get('property', '') or meta.get('name', '')
            if 'image' in prop.lower():
                content = meta['content']
                if content and not content.startswith('data:') and ('http' in content or content.startswith('/')):
                    asset_urls.add(urljoin(self.base_url, content))

        for captured_url, resource in self.network_resources.items():
            content_type = (resource.get('content_type') or '').split(';')[0].strip().lower()
            if content_type.startswith((
                'text/css',
                'application/javascript',
                'application/x-javascript',
                'image/',
                'font/',
                'application/json',
            )):
                asset_urls.add(captured_url)

        return asset_urls

    # ──────────────────────────────────────────────────────────────────────
    #  MAIN ENTRY POINT
    # ──────────────────────────────────────────────────────────────────────
    def process(self):
        html_content = None
        browser_closed = False
        total_steps = 6

        # ── Phase 1: Browser capture ────────────────────────────────────
        try:
            with sync_playwright() as p:
                self._log_progress(1, total_steps, "Iniciando navegador")
                self.log("Abrindo instancia do Chromium...")
                try:
                    browser = p.chromium.launch(
                        headless=True,
                        timeout=self.browser_launch_timeout_ms,
                        args=[
                            '--disable-dev-shm-usage', '--no-sandbox',
                            '--disable-setuid-sandbox', '--disable-gpu',
                            '--disable-extensions', '--disable-background-networking',
                            '--disable-default-apps', '--disable-sync',
                            '--disable-translate', '--mute-audio',
                            '--no-first-run', '--safebrowsing-disable-auto-update',
                        ]
                    )
                except Exception as launch_error:
                    self.log(f"Falha ao iniciar Chromium: {launch_error}")
                    self.log("Verifique se o Playwright/Chromium esta instalado.")
                    raise
                try:
                    context = browser.new_context(
                        user_agent=(
                            'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                            'AppleWebKit/537.36 (KHTML, like Gecko) '
                            'Chrome/120.0.0.0 Safari/537.36'
                        ),
                        viewport={'width': 1920, 'height': 1080},
                        device_scale_factor=1,
                    )
                    page = context.new_page()

                    # Network capture
                    def capture_response(response):
                        try:
                            if response.status != 200:
                                return
                            rurl = response.url
                            if rurl.startswith(('data:', 'blob:')):
                                return
                            if not self._should_capture_response(response):
                                return
                            content_length = response.headers.get('content-length', '').strip()
                            if content_length.isdigit() and int(content_length) > self.max_captured_resource_bytes:
                                return
                            body = response.body()
                            if not body or len(body) > self.max_captured_resource_bytes:
                                return
                            data = {
                                'body': body,
                                'content_type': response.headers.get('content-type', ''),
                            }
                            self._remember_network_resource(
                                rurl,
                                data,
                                request_url=response.request.url,
                            )
                        except Exception:
                            pass

                    page.on("response", capture_response)

                    self._log_progress(1, total_steps, f"Carregando {self.url}")
                    try:
                        page.goto(self.url, wait_until='domcontentloaded', timeout=45000)
                        try:
                            page.wait_for_load_state('networkidle', timeout=10000)
                        except Exception:
                            pass
                        self.log("✓ Página carregada")
                        page.wait_for_timeout(1500)
                    except Exception as e:
                        self.log(f"⚠️ Aviso de carregamento: {str(e)[:100]}")
                        self.log("⚠️ Tentando continuar...")

                    self.base_url = page.url

                    # Check for iframe content
                    iframe_content, is_iframe = self._extract_iframe_content(page)

                    if not is_iframe:
                        self.log("📜 Rolando página para carregar conteúdo lazy...")
                        self._scroll_page(page)
                        page.wait_for_timeout(1000)

                    # Cookies → requests session
                    cookies = context.cookies()
                    self.session = self._create_session()
                    self.session.headers.update({
                        'User-Agent': (
                            'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                            'AppleWebKit/537.36 (KHTML, like Gecko) '
                            'Chrome/120.0.0.0 Safari/537.36'
                        ),
                        'Accept': '*/*',
                        'Referer': self.base_url,
                    })
                    for ck in cookies:
                        self.session.cookies.set(
                            ck['name'], ck['value'],
                            domain=ck.get('domain', '')
                        )

                    # Get HTML
                    if is_iframe and iframe_content:
                        html_content = iframe_content
                        self.log("✨ Usando conteúdo extraído do iframe")
                    else:
                        html_content = page.content()

                    self._log_progress(2, total_steps, f"Capturados {len(self.network_resources)} recursos de rede")

                    # Capture dynamic CSS
                    try:
                        self.log("Extraindo estilos dinamicos do navegador...")
                        self.dynamic_css = page.evaluate("""() => {
                            let styles = '';
                            for (const sheet of document.styleSheets) {
                                try {
                                    const rules = sheet.cssRules || sheet.rules;
                                    if (rules)
                                        for (const rule of rules)
                                            styles += rule.cssText + '\\n';
                                } catch(e) {}
                            }
                            return styles;
                        }""")
                    except Exception:
                        self.dynamic_css = ""

                except Exception as e:
                    self.log(f"❌ Erro durante navegação: {e}")
                    raise
                finally:
                    try:
                        if 'context' in locals():
                            context.close()
                        if 'browser' in locals():
                            browser.close()
                        browser_closed = True
                        self.log("Navegador fechado")
                    except Exception:
                        pass

        except Exception as e:
            if not browser_closed:
                self.log(f"❌ Erro fatal no navegador: {e}")
            if html_content is None:
                self._close_session()
                return False

        # ── Phase 2: Parse & collect assets ─────────────────────────────
        self._log_progress(3, total_steps, "Processando HTML e assets")
        soup = BeautifulSoup(html_content, 'html.parser')

        # Ensure <head> exists
        if not soup.head:
            head = soup.new_tag('head')
            if soup.html:
                soup.html.insert(0, head)
            else:
                soup.insert(0, head)

        # Fix scroll
        self._fix_scroll_blocking(soup)

        # Remove wrapper iframes
        for iframe in list(soup.find_all('iframe')):
            if iframe.get('srcdoc') or 'preview' in str(iframe.get('class', '')).lower():
                iframe.decompose()

        # ── Collect all asset URLs for bulk download ────────────────────
        asset_urls = set()

        # Images (src, srcset, lazy-load attrs)
        for elem in soup.find_all(['img', 'source', 'video', 'audio', 'picture', 'input']):
            for attr in ('src', 'data-src', 'data-original', 'data-lazy-src',
                         'data-url', 'data-image', 'data-bg', 'poster'):
                val = elem.get(attr)
                if val and not val.startswith(('data:', 'blob:', '#')):
                    asset_urls.add(urljoin(self.base_url, val))
            for attr in ('srcset', 'data-srcset'):
                ss = elem.get(attr)
                if ss:
                    for part in ss.split(','):
                        tok = part.strip().split()
                        if tok:
                            asset_urls.add(urljoin(self.base_url, tok[0]))

        # Scripts
        for script in soup.find_all('script', src=True):
            asset_urls.add(urljoin(self.base_url, script['src']))

        # Links (stylesheets, favicons, etc.)
        for link in soup.find_all('link', href=True):
            asset_urls.add(urljoin(self.base_url, link['href']))

        # Background images in data attrs
        for elem in soup.find_all(attrs={'data-background': True}):
            bg = elem['data-background']
            if bg and not bg.startswith('data:'):
                asset_urls.add(urljoin(self.base_url, bg))

        # Meta images (og:image etc.)
        for meta in soup.find_all('meta', attrs={'content': True}):
            prop = meta.get('property', '') or meta.get('name', '')
            if 'image' in prop.lower():
                c = meta['content']
                if c and not c.startswith('data:') and ('http' in c or c.startswith('/')):
                    asset_urls.add(urljoin(self.base_url, c))

        # Also keep dynamic resources captured during page execution.
        for captured_url, resource in self.network_resources.items():
            content_type = (resource.get('content_type') or '').split(';')[0].strip().lower()
            if content_type.startswith((
                'text/css',
                'application/javascript',
                'application/x-javascript',
                'image/',
                'font/',
                'application/json',
            )):
                asset_urls.add(captured_url)

        # ── Bulk download ───────────────────────────────────────────────
        self.log(f"Lista de assets montada com {len(asset_urls)} itens")
        self._log_progress(4, total_steps, "Baixando e consolidando assets")
        self._bulk_download(asset_urls)

        # ── Phase 3: Rewrite references ─────────────────────────────────
        self.log("🔗 Atualizando referências no HTML...")

        # Dynamic CSS → inline <style>
        if self.dynamic_css:
            processed_css = self._rewrite_css_urls(self.dynamic_css, self.base_url)
            st = soup.new_tag('style')
            st['data-source'] = 'browser-dynamic'
            st.string = processed_css
            soup.head.append(st)

        # Remove external stylesheet <link>s (content already in dynamic CSS)
        for link in list(soup.find_all('link', rel='stylesheet')):
            link.decompose()

        # Inline <style> tags
        self._log_progress(5, total_steps, "Atualizando referencias no HTML")
        style_tags = soup.find_all('style')
        self.log(f"Processando estilos inline ({len(style_tags)} blocos)...")
        for style_tag in style_tags:
            if style_tag.string:
                style_tag.string = self._rewrite_css_urls(style_tag.string, self.base_url)

        # Scripts – inline the content
        external_scripts = list(soup.find_all('script', src=True))
        self.log(f"Processando scripts ({len(external_scripts)} externos)...")
        for script in external_scripts:
            src = script.get('src')
            if not src or src.startswith('data:'):
                continue
            abs_url = urljoin(self.base_url, src)
            js_content = None
            # Try network capture first
            res = self.network_resources.get(abs_url)
            if res:
                try:
                    js_content = res['body'].decode('utf-8', errors='ignore')
                except Exception:
                    pass
            # Fallback HTTP
            if not js_content and self.session:
                try:
                    resp = self.session.get(abs_url, timeout=15, verify=False)
                    if resp.status_code == 200:
                        js_content = resp.text
                except Exception:
                    pass
            if js_content:
                script.string = js_content
                del script['src']
                for a in ('integrity', 'crossorigin'):
                    if script.has_attr(a):
                        del script[a]

        # Images & media
        media_elements = soup.find_all(['img', 'source', 'video', 'audio', 'picture', 'input'])
        self.log(f"Processando imagens e midia ({len(media_elements)} elementos)...")
        for elem in media_elements:
            # Lazy-load → src
            for attr in ('data-src', 'data-original', 'data-lazy-src',
                         'data-url', 'data-image', 'data-bg'):
                lazy = elem.get(attr)
                if lazy:
                    local = self._get_resource(lazy)
                    if local and local != lazy:
                        elem['src'] = local
                        del elem[attr]
                        break

            src = elem.get('src')
            if src and not src.startswith('data:'):
                local = self._get_resource(src)
                if local and local != src:
                    elem['src'] = local

            for attr in ('srcset', 'data-srcset'):
                ss = elem.get(attr)
                if ss:
                    elem[attr] = self._process_srcset(ss)

            if elem.name == 'video' and elem.get('poster'):
                poster = elem['poster']
                local = self._get_resource(poster)
                if local and local != poster:
                    elem['poster'] = local

        # Inline style url()
        styled_elements = soup.find_all(attrs={'style': True})
        self.log(f"Processando atributos de estilo inline ({len(styled_elements)} elementos)...")
        for elem in styled_elements:
            s = elem['style']
            if 'url(' in s:
                elem['style'] = self._rewrite_css_urls(s, self.base_url)

        # Favicons & meta links
        for link in soup.find_all('link'):
            if link.get('href') and link.get('rel'):
                rel = ' '.join(link['rel']) if isinstance(link['rel'], list) else link['rel']
                if any(k in rel.lower() for k in ('icon', 'apple-touch', 'manifest')):
                    href = link['href']
                    if not href.startswith('data:'):
                        local = self._get_resource(href)
                        if local and local != href:
                            link['href'] = local

        # Meta og:image etc.
        for meta in soup.find_all('meta', attrs={'content': True}):
            prop = meta.get('property', '') or meta.get('name', '')
            if 'image' in prop.lower():
                c = meta['content']
                if c and not c.startswith('data:') and ('http' in c or c.startswith('/')):
                    local = self._get_resource(c)
                    if local and local != c:
                        meta['content'] = local

        # data-background
        for elem in soup.find_all(attrs={'data-background': True}):
            bg = elem['data-background']
            if bg and not bg.startswith('data:'):
                local = self._get_resource(bg)
                if local and local != bg:
                    elem['data-background'] = local

        # Fix navigation links for offline
        self.log("Corrigindo links de navegacao...")
        for a in soup.find_all('a', href=True):
            href = a['href']
            if href == '/':
                a['href'] = '#'
            elif href.startswith('/') and not href.startswith('//'):
                a['href'] = '#'

        # Clean framework scripts
        self._clean_framework_scripts(soup)

        # ── Save ────────────────────────────────────────────────────────
        self._log_progress(6, total_steps, "Salvando arquivo final")
        out_path = os.path.join(self.output_dir, 'index.html')
        with open(out_path, 'w', encoding='utf-8') as f:
            f.write(str(soup))

        self.log("Concluido! Site unificado em um unico arquivo HTML.")
        self._close_session()
        return True


# ═══════════════════════════════════════════════════════════════════════════
#  Utility functions used by app.py
# ═══════════════════════════════════════════════════════════════════════════

def get_site_name(url):
    """Extract a clean site name from URL for the zip filename."""
    parsed = urlparse(url)
    domain = parsed.netloc.replace('www.', '')
    clean = re.sub(r'[^a-zA-Z0-9.-]', '_', domain)
    if parsed.path and parsed.path != '/':
        path_part = re.sub(r'[^a-zA-Z0-9]', '_', parsed.path.strip('/'))[:30]
        clean = f"{clean}_{path_part}"
    return clean


def zip_directory(folder_path, output_path, progress_callback=None):
    """Create a ZIP archive from a directory."""
    import zipfile

    fast_store_extensions = {
        '.jpg', '.jpeg', '.png', '.webp', '.gif', '.svg', '.mp4', '.webm',
        '.mp3', '.wav', '.woff', '.woff2', '.ttf', '.otf', '.zip', '.gz',
        '.pdf'
    }

    try:
        files_to_zip = []
        for root, _dirs, files in os.walk(folder_path):
            for fname in files:
                fpath = os.path.join(root, fname)
                arcname = os.path.relpath(fpath, folder_path)
                files_to_zip.append((fpath, arcname))

        file_count = len(files_to_zip)
        if progress_callback:
            progress_callback(f"📦 Compactando {file_count} arquivos...")

        with zipfile.ZipFile(output_path, 'w', compression=zipfile.ZIP_STORED) as zipf:
            processed = 0
            for fpath, arcname in files_to_zip:
                try:
                    file_size = os.path.getsize(fpath)
                    ext = os.path.splitext(fpath)[1].lower()
                    if progress_callback:
                        progress_callback(
                            f"📦 Compactando arquivo {processed + 1}/{file_count}: {os.path.basename(arcname)}"
                        )

                    compression = zipfile.ZIP_STORED
                    compresslevel = None

                    if ext not in fast_store_extensions and file_size < 2 * 1024 * 1024:
                        compression = zipfile.ZIP_DEFLATED
                        compresslevel = 1

                    if compression == zipfile.ZIP_STORED:
                        with open(fpath, 'rb') as src, zipf.open(arcname, 'w', force_zip64=True) as dest:
                            shutil.copyfileobj(src, dest, length=1024 * 1024)
                    else:
                        zipf.write(fpath, arcname, compress_type=compression, compresslevel=compresslevel)

                    processed += 1
                    if progress_callback and processed == file_count:
                        progress_callback(f"📦 Compactacao finalizada: {processed}/{file_count}")
                except Exception as e:
                    print(f"⚠️ Pulo arquivo {os.path.basename(fpath)}: {e}")
        return output_path
    except Exception as e:
        print(f"❌ Erro ao criar ZIP: {e}")
        raise
