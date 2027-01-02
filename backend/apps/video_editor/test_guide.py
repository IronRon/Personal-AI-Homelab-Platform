import re
import subprocess
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from .models import VideoProject
from apps.core.owner_test_support import OwnerTestCase as TestCase


class VideoGuideTests(TestCase):
    def test_guide_is_standalone_and_does_not_run_project_or_media_work(self):
        project_manager = VideoProject.objects
        with (
            patch.object(project_manager, 'prefetch_related') as project_query,
            patch('apps.video_editor.views.enqueue_transcription') as enqueue_transcription,
            patch('apps.video_editor.views.enqueue_audio_analysis') as enqueue_audio_analysis,
            patch('apps.video_editor.views.enqueue_frame_extraction') as enqueue_frame_extraction,
            patch('apps.video_editor.views.enqueue_draft') as enqueue_draft,
            patch('apps.video_editor.views.enqueue_render') as enqueue_render,
            patch('apps.video_editor.services.drafting.OllamaService') as ollama_service,
            patch('apps.video_editor.services.jobs.run_next_job') as run_next_job,
        ):
            response = self.client.get(reverse('video_how_it_works'))

        self.assertEqual(response.status_code, 200)
        context = response.context[-1].flatten()
        self.assertIs(context['video_editor_ui'], True)
        self.assertNotIn('project', context)
        self.assertNotIn('projects', context)
        project_query.assert_not_called()
        enqueue_transcription.assert_not_called()
        enqueue_audio_analysis.assert_not_called()
        enqueue_frame_extraction.assert_not_called()
        enqueue_draft.assert_not_called()
        enqueue_render.assert_not_called()
        ollama_service.assert_not_called()
        run_next_job.assert_not_called()
        self.assertEqual(response.resolver_match.url_name, 'video_how_it_works')

    def test_guide_explains_the_seven_scenes_and_workflow_boundaries(self):
        response = self.client.get(reverse('video_how_it_works'))
        self.assertEqual(response.status_code, 200)
        for heading in (
            'How the Video Editor Works',
            'You direct the edit. The tools do bounded jobs.',
            'Copy recordings in. Match cameras with care.',
            'Ask for analysis when you want it.',
            'A local model receives prepared evidence, not raw video.',
            'Review is the default. Auto-approval is an explicit choice.',
            'The render is queued work—not an instant preview.',
            'Know what exists—and what remains future work.',
        ):
            with self.subTest(heading=heading):
                self.assertContains(response, heading)

        for essential_text in (
            'Long gameplay and optional facecam become a shorter highlight.',
            'inbox originals are left untouched',
            'Pairing and offset suggestions come from recording metadata',
            'A positive facecam offset means the facecam starts later.',
            'Clip start and end values refer to',
            'source time in the gameplay recording',
            'Raw video and audio recordings are not sent to the model.',
            'Vision is a separate opt-in',
            'Review is the default.',
            'It is not the default to auto-approve',
            'running Video Editor worker',
            'processes the queue; FFmpeg assembles the output.',
            'There is no live progress feed, in-page video player, or interactive timeline preview.',
            'the product does not publish or upload your edit.',
            'Future automation is not implemented.',
        ):
            with self.subTest(essential_text=essential_text):
                self.assertContains(response, essential_text, html=False)

        self.assertEqual(
            len(re.findall(r'<section class="guide-scene(?: reverse)?(?:"| )', response.content.decode())),
            7,
        )

    def test_fallback_keeps_all_chapters_and_details_available(self):
        response = self.client.get(reverse('video_how_it_works'))
        html = response.content.decode()

        main_regions = re.findall(
            r'<main\b(?=[^>]*\bid="main-content")[^>]*>.*?</main\s*>',
            html,
            re.IGNORECASE | re.DOTALL,
        )
        self.assertEqual(len(main_regions), 1)
        guide_content = main_regions[0]
        self.assertIn('<div class="video-guide">', guide_content)
        self.assertIn('<footer class="guide-footer">', guide_content)
        self.assertNotRegex(guide_content, re.compile(r'<(form|input|video)\b', re.IGNORECASE))
        self.assertContains(response, '<nav class="guide-nav" aria-label="How the Video Editor Works">', html=False)
        self.assertContains(response, 'href="#big-picture"', html=False)
        self.assertContains(response, 'href="#boundaries"', html=False)
        self.assertContains(response, 'aria-hidden="true"', html=False)
        section_tags = re.findall(r'<section class="guide-scene[^>]*>', html)
        self.assertEqual(len(section_tags), 7)
        for section in section_tags:
            self.assertNotIn(' hidden', section)
            self.assertNotIn('aria-hidden', section)
            self.assertIn('tabindex="-1"', section)
        self.assertEqual(len(re.findall(r'<details>', html)), 8)
        self.assertEqual(len(re.findall(r'<summary>More detail:', html)), 7)
        self.assertContains(response, 'class="guide-back" aria-controls="pipeline-camera"')
        self.assertContains(response, 'class="guide-next" aria-controls="pipeline-camera"')
        self.assertContains(response, 'class="guide-chapter" aria-live="polite" aria-atomic="true"')

    def test_storyboard_diagrams_are_labelled_and_reduced_motion_is_supported(self):
        response = self.client.get(reverse('video_how_it_works'))
        html = response.content.decode()
        review = re.search(r'<section[^>]*id="review".*?</section>', html, re.DOTALL).group()
        future = re.search(r'<section[^>]*id="boundaries".*?</section>', html, re.DOTALL).group()

        self.assertIn('aria-hidden="true"', review)
        self.assertIn('ILLUSTRATIVE TIMELINE · NOT PLAYABLE', review)
        self.assertEqual(review.count('class="guide-clip-arrival"'), 3)
        self.assertIn('non-playable, not an editing control', review)
        self.assertIn('aria-hidden="true"', future)
        for label in ('FUTURE CONCEPT · NOT IMPLEMENTED', 'FOOTAGE',
                      'LESS-INPUT', 'ANALYSIS / EDIT', 'FINISHED VIDEO'):
            with self.subTest(label=label):
                self.assertIn(label, future)
        self.assertIn('stroke-dasharray', future)
        self.assertIn('guide-clip-arrive', html)
        self.assertRegex(
            html,
            r'(?s)@media\s*\(prefers-reduced-motion:\s*reduce\).*?'
            r'\.video-guide,\s*\.video-guide\s*\*.*?animation:\s*none\s*!important',
        )

    def test_map_has_accessible_controls_and_honest_workflow_boundaries(self):
        response = self.client.get(reverse('video_how_it_works'))
        html = response.content.decode()
        self.assertContains(response, 'Inside the Edit')
        self.assertContains(response, '<summary>Inside this step</summary>')
        self.assertContains(response, 'touch-action: pan-y pinch-zoom')
        self.assertContains(response, 'id="pipeline-camera"')
        self.assertContains(response, 'aria-describedby="map-help"')
        self.assertEqual(len(re.findall(r'<button[^>]+data-stop=', html)), 8)
        for label in ('Speech transcript', 'Waveform peaks', 'Source frames',
                      'CHECK SYNC', 'separately queued worker jobs',
                      'not edited-output time', 'no real or simulated job progress',
                      'FUTURE CONCEPT · NOT IMPLEMENTED', 'facecam audio is not mixed',
                      'capability-checked model', 'actual output remains unverified'):
            self.assertIn(label, html)
        self.assertNotIn("slide.hidden =", html)
        self.assertNotIn("addEventListener('wheel'", html)
        self.assertNotIn('placeholder', html.lower())
        self.assertNotIn('infinite', html)
        self.assertNotIn('740px', html)
        self.assertIn('.topbar { z-index: 10; }', html)
        self.assertIn('overflow: clip; isolation: isolate;', html)

    def test_all_seven_map_stages_have_complete_art_and_purposeful_beats(self):
        html = self.client.get(reverse('video_how_it_works')).content.decode()
        svg = re.search(r'<svg class="pipeline-map".*?</svg>', html, re.DOTALL).group()
        self.assertEqual(re.findall(r'data-scene="(\d)"', svg), list('1234567'))
        for stage, artwork in enumerate((
            'record-strip', 'align-track', 'evidence', 'validated-card',
            'edit-clip', 'assembly', 'output-file',
        ), 1):
            with self.subTest(stage=stage):
                self.assertRegex(html, rf'\[data-stage="{stage}"\] \.{artwork}')
                self.assertIn(f'class="{artwork}', svg)
        for label in ('VALIDATE RANGES', 'REVIEW FIRST', 'SNAPSHOT',
                      'Queued', 'FFmpeg', 'MP4 · DOWNLOAD', 'FUTURE CONCEPT'):
            self.assertIn(label, svg)
        self.assertIn('window.clearTimeout(returnTimer)', html)
        self.assertIn('6200', html)
        self.assertIn('select the Overview button', html)

    def test_optional_sound_is_off_and_requires_deliberate_gesture(self):
        html = self.client.get(reverse('video_how_it_works')).content.decode()
        self.assertIn('class="sound-toggle" aria-pressed="false"', html)
        self.assertIn('Enable optional sounds</button>', html)
        self.assertIn('id="sound-status" class="sound-status" role="status"', html)
        self.assertIn('Sound off · optional transition cues only.', html)
        self.assertIn('let soundOn = false;', html)
        script = re.search(r'<script>(.*?)</script>', html, re.DOTALL).group(1)
        gesture = script.index("soundButton.addEventListener('click'")
        self.assertGreater(script.index('new AudioContext()'), gesture)
        self.assertGreater(script.index('soundState(true'), script.index('await audio.resume()'))
        self.assertIn("audio.state !== 'running'", script)
        self.assertIn('Sound unavailable or blocked · navigation still works.', html)
        self.assertNotRegex(script, r'\b(fetch|XMLHttpRequest|localStorage)\b')

    @skipUnless(
        Path('/System/Library/Frameworks/JavaScriptCore.framework/Versions/A/Helpers/jsc').is_file(),
        'JavaScriptCore command-line runtime is unavailable',
    )
    def test_navigation_and_initialization_failure_in_isolated_javascript(self):
        response = self.client.get(reverse('video_how_it_works'))
        script = re.search(r'<script>(.*?)</script>', response.content.decode(), re.DOTALL).group(1)
        # A tiny DOM double exercises the presentation controller, not browser layout.
        harness = r"""
        function assert(ok, message) { if (!ok) throw new Error(message); }
        class Classes {
          constructor(root) { this.values = new Set(); this.root = root; }
          add(name) {
            if (this.root && failMode === 'enable' && name === 'is-enhanced') throw Error('setup');
            this.values.add(name);
          }
          remove(name) { this.values.delete(name); }
          toggle(name, on) { if (on) this.values.add(name); else this.values.delete(name); }
          contains(name) { return this.values.has(name); }
        }
        class Element {
          constructor(id, root) {
            this.id = id; this.hidden = false; this.disabled = false;
            this.dataset = {chapter: id}; this.classList = new Classes(root);
            this.attributes = {}; this.listeners = {}; this.textContent = '';
          }
          addEventListener(type, fn) {
            if (this.id === 'next' && failMode === 'listener') throw Error('setup');
            this.listeners[type] = fn;
          }
          setAttribute(key, value) { this.attributes[key] = value; }
          removeAttribute(key) { delete this.attributes[key]; }
          getAttribute(key) { return this.attributes[key] || null; }
          contains(element) { return element === this; }
          focus() { document.activeElement = this; }
          click(event) { if (this.listeners.click) return this.listeners.click(event || {}); }
        }
        const slides = Array.from({length: 7}, (_, i) => new Element('chapter' + i, false));
        const stops = Array.from({length: 8}, (_, i) => new Element('stop' + i, false));
        const map = new Element('map', false);
        const viewport = new Element('viewport', false);
        viewport.clientWidth = 1200;
        const svg = new Element('svg', false);
        const title = new Element('title', false);
        const sentence = new Element('sentence', false);
        const detail = new Element('detail', false);
        const sound = new Element('sound', false);
        sound.setAttribute('aria-pressed', 'false');
        const soundStatus = new Element('sound-status', false);
        let contexts = 0, resumes = 0, tones = 0, stopped = 0;
        const voices = [];
        class AudioFake {
          constructor() { contexts++; AudioFake.latest = this; this.state = 'suspended'; this.currentTime = 0; }
          addEventListener(type, fn) { this.stateChanged = fn; }
          resume() {
            resumes++;
            if (failMode === 'audio-blocked') return Promise.reject(Error('blocked'));
            if (failMode !== 'audio-suspended') this.state = 'running';
            return Promise.resolve();
          }
          createOscillator() {
            tones++;
            const voice = {frequency: {setValueAtTime() {}, exponentialRampToValueAtTime() {}},
              connect() {}, disconnect() {}, start() {}, stop() { stopped++; }};
            voices.push(voice);
            return voice;
          }
          createGain() {
            return {gain: {setValueAtTime() {}, exponentialRampToValueAtTime() {}},
              connect() {}, disconnect() {}};
          }
        }
        const back = new Element('back', false);
        const next = new Element('next', false);
        const chapter = new Element('chapter', false);
        const guide = new Element('guide', true);
        guide.querySelectorAll = () => stops;
        guide.querySelector = selector => ({
          '.guide-back': back, '.guide-next': next, '.guide-chapter': chapter,
          '.inside-edit': map, '.map-viewport': viewport, '.pipeline-map': svg,
          '.map-title': title, '.map-sentence': sentence, '.map-detail': detail,
          '.sound-toggle': sound, '.sound-status': soundStatus
        })[selector];
        const document = {
          activeElement: null,
          hidden: false,
          listeners: {},
          addEventListener: function(type, fn) { this.listeners[type] = fn; },
          querySelector: () => guide,
          getElementById: () => null
        };
        let frames = [], timers = new Map(), serial = 0;
        const motion = {matches: failMode !== 'animated', addEventListener: function(type, fn) { this.changed = fn; }};
        const window = {
          location: {hash: ''},
          listeners: {},
          AudioContext: failMode === 'audio-missing' ? undefined : AudioFake,
          matchMedia: () => motion,
          clearTimeout: id => timers.delete(id),
          setTimeout: (fn, delay) => { const id = ++serial; timers.set(id, fn); return id; },
          cancelAnimationFrame: id => { frames = frames.filter(f => f[0] !== id); },
          requestAnimationFrame: fn => {
            assert(!motion.matches, 'Reduced motion must not animate');
            const id = ++serial; frames.push([id, fn]); return id;
          },
          addEventListener: function(type, fn) { this.listeners[type] = fn; }
        };
        function settleFrames() {
          for (let time = 0; frames.length && time < 2000; time += 100) {
            const pending = frames; frames = []; pending.forEach(f => f[1](time));
          }
        }
        """
        success = r"""
        assert(guide.classList.contains('is-enhanced'), 'enhancement');
        assert(slides.every(s => !s.hidden), 'original chapters remain reachable');
        assert(back.disabled && !next.disabled && chapter.textContent.includes('Overview'), 'initial controls');
        assert(svg.getAttribute('viewBox') === '0 0 2900 600', 'whole map');
        next.click();
        assert(map.dataset.stage === '1' && stops[1].getAttribute('aria-current') === 'step', 'next and current');
        assert(svg.getAttribute('viewBox') === '-135 60 680 480', 'camera zoom');
        assert(document.activeElement === null, 'no focus theft');
        let prevented = false;
        viewport.listeners.keydown({key: 'ArrowRight', preventDefault: () => { prevented = true; }});
        assert(prevented && map.dataset.stage === '2', 'keyboard right');
        assert(svg.getAttribute('viewBox') === '255 60 680 480', 'camera moves right');
        prevented = false;
        viewport.listeners.keydown({key: 'ArrowDown', preventDefault: () => { prevented = true; }});
        assert(!prevented, 'vertical navigation not trapped');
        assert(!viewport.listeners.wheel, 'no wheel trap');
        viewport.listeners.touchstart({touches: [{clientX: 200, clientY: 100}]});
        viewport.listeners.touchend({changedTouches: [{clientX: 100, clientY: 102}]});
        assert(map.dataset.stage === '3', 'horizontal swipe');
        stops[7].click();
        assert(next.disabled && !back.disabled && title.textContent.includes('MP4'), 'bounded final scene');
        next.click();
        assert(map.dataset.stage === '7', 'bounded endpoint');
        stops[0].click();
        assert(svg.getAttribute('viewBox') === '0 0 2900 600' && back.disabled, 'overview restores map');
        assert(window.location.hash === '', 'ordinary fragment links untouched');
        assert(contexts === 0 && resumes === 0 && tones === 0, 'sound off without AudioContext initialization');
        assert(sound.getAttribute('aria-pressed') === 'false', 'sound default');
        (async () => {
          await sound.click();
          if (failMode.startsWith('audio-')) {
            assert(sound.getAttribute('aria-pressed') === 'false' && tones === 0, 'blocked/missing audio stays off');
            assert(soundStatus.textContent.includes('unavailable or blocked'), 'visible audio error');
            next.click();
            assert(map.dataset.stage === '1', 'audio failure cannot break navigation');
          } else {
            assert(contexts === 1 && resumes === 1 && tones === 1, 'gesture resumes before reduced-motion tick');
            assert(sound.getAttribute('aria-pressed') === 'true', 'sound explicitly enabled');
            next.click();
            assert(tones === 2, 'transition cue');
            await sound.click();
            assert(sound.getAttribute('aria-pressed') === 'false' && stopped > 0, 'mute stops cues');
            next.click(); assert(tones === 2, 'muted navigation silent');
            await sound.click();
            assert(contexts === 1 && resumes === 2, 'explicit re-enable reuses context');
            AudioFake.latest.state = 'suspended'; AudioFake.latest.stateChanged();
            assert(sound.getAttribute('aria-pressed') === 'false', 'suspended context never claims enabled');
            assert(soundStatus.textContent.includes('paused or blocked'), 'visible suspended status');
          }
          print('sound assertions complete');
        })().catch(error => { print(error); quit(1); });
        """
        animated = r"""
        settleFrames();
        stops[4].click();
        const before = svg.getAttribute('viewBox');
        const first = frames.shift(); first[1](0);
        const second = frames.shift(); second[1](300);
        assert(svg.getAttribute('viewBox') !== before, 'camera interpolates');
        settleFrames();
        assert(svg.getAttribute('viewBox') === '1065 60 680 480', 'AI destination');
        stops[7].click(); assert(timers.size === 1, 'one bounded final return');
        document.hidden = true; document.listeners.visibilitychange();
        assert(timers.size === 0, 'background tab cancels overview timer');
        document.hidden = false; stops[7].click();
        stops[5].click(); assert(timers.size === 0, 'navigation cancels return');
        stops[7].click();
        const finish = Array.from(timers.values())[0]; timers.clear(); finish(); settleFrames();
        assert(map.dataset.stage === '0' && svg.getAttribute('viewBox') === '0 0 2900 600', 'final overview');
        stops[7].click(); motion.matches = true; motion.changed();
        assert(timers.size === 0 && frames.length === 0, 'reduced motion cancels timed movement');
        assert(svg.getAttribute('viewBox') === '2240 60 680 480', 'immediate static final');
        stops[0].click(); assert(back.disabled, 'explicit overview for reduced motion');
        assert(contexts === 0, 'animated tour also silent by default');
        """
        failure = r"""
        assert(!guide.classList.contains('is-enhanced'), 'fallback class');
        assert(slides.every(s => !s.hidden), 'all chapters must remain visible');
        assert(stops.every(stop => !stop.getAttribute('aria-current')), 'no active marker');
        assert(!guide.listeners.click, 'fallback fragment links not intercepted');
        """
        executable = '/System/Library/Frameworks/JavaScriptCore.framework/Versions/A/Helpers/jsc'
        for mode, assertions in (
            ('none', success), ('listener', failure), ('enable', failure),
            ('audio-missing', success), ('audio-blocked', success),
            ('audio-suspended', success), ('animated', animated),
        ):
            with self.subTest(mode=mode):
                result = subprocess.run(
                    [executable, '-e', f'const failMode = "{mode}";\n' + harness + script + assertions],
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                if assertions == success:
                    self.assertIn('sound assertions complete', result.stdout)


class VideoOverviewGuideLinkTests(TestCase):
    def test_overview_links_to_the_guide_and_describes_current_optional_ai(self):
        VideoProject.objects.create(name='Synthetic overview project')

        response = self.client.get(reverse('video_project_list'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            f'<a class="video-guide-link" href="{reverse("video_how_it_works")}">'
            'How the Video Editor Works',
        )
        self.assertContains(response, '.video-guide-link {')
        self.assertContains(response, '.video-guide-link:focus-visible {')
        self.assertContains(response, 'Optional transcription, audio and frame analysis, and AI-assisted draft suggestions')
        self.assertNotContains(response, 'will be added in a later milestone')
