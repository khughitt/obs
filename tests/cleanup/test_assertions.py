"""Cleanup evidence is a conservative grammar, never a prose intent guess."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from obs.cleanup import _assertions

CASES = json.loads((Path(__file__).parents[1] / 'fixtures/cleanup_cases.json').read_text())
ANCHOR = CASES[2]['task']


def task(*texts):
    return {'id': 'demo-000001', 'notes': [
        {'at': '2026-10-06T22:27:39Z', 'by': 'main', 'text': t} for t in texts]}


def record(**fields):
    return dict(host='host-a', kind='worktree', path='.worktrees/feature', state='kept',
                verification='verified', purpose='Review implementation',
                next_owner='task:demo-000002', cleanup_trigger='After review', **fields)


def retained(r):
    return 'retained: ' + json.dumps(r)


class Parse(unittest.TestCase):
    def test_transfer_target_ids_do_not_become_condition_or_disposal_words(self):
        for prefix in ('if', 'no', 'when', 'not', 'never', 'removed', 'deleted'):
            target = prefix + '-000001'
            r = record(version=1)
            r.update(state='released', next_owner='none', cleanup_trigger='none',
                     purpose='Transferred to ' + target + '; custody transferred and bytes remain in place')
            parsed = _assertions.parse_notes(task(retained(r)))['retained'][0]
            self.assertEqual((parsed['release_kind'], parsed['target']), ('transfer', target), prefix)
            r['purpose'] = 'Transferred to ' + target + ' if review passed; custody transferred and bytes remain in place'
            self.assertEqual(_assertions.parse_notes(task(retained(r)))['retained'][0]['release_kind'], 'unknown')

    def test_decoder_recursion_is_visible_invalid_evidence(self):
        raw = '{"version":1}'
        with patch.object(_assertions.json, 'loads', side_effect=RecursionError):
            item = _assertions.parse_notes(task('retained: ' + raw))['retained'][0]
        self.assertFalse(item['valid'])
        self.assertEqual(item['raw'], raw)
        self.assertIn('malformed_json', item['errors'])

    def test_frozen_retention_v1_record_vectors(self):
        cases = json.loads((Path(__file__).parents[1] / 'fixtures/retention-v1.json').read_text())
        for case in cases:
            if case['kind'] != 'record':
                continue  # This reader exposes manifests as locators, not verified payloads.
            with self.subTest(case=case['name']):
                parsed = _assertions.parse_notes(task('retained: ' + case['raw']))['retained'][0]
                historical = case['name'] == 'missing-version'
                self.assertEqual(parsed['valid'], historical or case['structural_valid'])
                self.assertEqual(parsed['raw'], case['raw'])
                if historical:
                    self.assertEqual(parsed['format'], 'historical-unversioned')
                elif case['structural_valid']:
                    self.assertEqual(parsed['format'], 'retention-1')

    def test_v1_conditional_fields_do_not_leak_between_variants(self):
        for fields in [dict(sha256='a' * 64), dict(manifest=None),
                       dict(handoff='not a user owner'), dict(verification_action='resolved'),
                       dict(path='relative/path'), dict(cleanup_trigger='line\nbreak'),
                       dict(next_owner='session:codex:bad id')]:
            with self.subTest(fields=fields):
                r = dict(record(), version=1, **fields)
                self.assertFalse(_assertions.parse_notes(task(retained(r)))['retained'][0]['valid'])
        unknown = dict(record(), version=1)
        unknown.update(kind='scratch', path='$WORK_ROOT/demo/data', verification='unknown',
                       verification_action='Inspect data', manifest=None)
        self.assertFalse(_assertions.parse_notes(task(retained(unknown)))['retained'][0]['valid'])
        unknown['sha256'] = None
        del unknown['manifest']
        self.assertFalse(_assertions.parse_notes(task(retained(unknown)))['retained'][0]['valid'])

    def test_versions_and_duplicate_keys_cannot_supply_release_commit_evidence(self):
        released = dict(record(), version=2)
        released.update(state='released', next_owner='none', cleanup_trigger='none',
                        purpose='Removed after merged abcdef1 into main')
        for raw in [json.dumps(released), json.dumps(dict(released, version=True)),
                    json.dumps(dict(released, version='1')),
                    json.dumps(dict(released, version=1))[:-1] + ', "version": 1}']:
            with self.subTest(raw=raw):
                parsed = _assertions.parse_notes(task('retained: ' + raw))
                self.assertFalse(parsed['retained'][0]['valid'])
                self.assertEqual(parsed['commits'], [])

    def test_retention_checkpoint_is_opaque_dated_evidence(self):
        for case in CASES[4:]:
            with self.subTest(case=case['name']):
                text = case['text']; original = task(text)
                parsed = _assertions.parse_notes(original)
                self.assertEqual(parsed.get('checkpoints'), [dict(source='task:demo-000001:note:0',
                    at_ms=1791325659000, text=text, harness_session=None, harness_session_source=None)])
                self.assertEqual(parsed['commits'], [])
                self.assertEqual(parsed['cleanup'], [])
                self.assertEqual(parsed['notes'][0]['text'], text)
                self.assertEqual(original, task(text))

    def test_incomplete_checkpoint_does_not_supply_cleanup_evidence(self):
        case = next(c for c in CASES if c['name'] == 'checkpoint_incomplete')
        parsed = _assertions.parse_notes(task(case['text']))
        self.assertEqual(len(parsed.get('checkpoints', [])), 1)
        self.assertEqual(parsed['commits'], [])
        self.assertEqual(parsed['cleanup'], [])

    def test_literal_lore_incomplete_checkpoint(self):
        case = next(c for c in CASES if c['name'] == 'checkpoint_lore_incomplete')
        original = task(case['text'])
        original['notes'][0].update(harness_session='codex:writer-fixture',
                                    harness_session_source='CODEX_THREAD_ID')
        parsed = _assertions.parse_notes(original)
        self.assertEqual(parsed['checkpoints'], [dict(source='task:demo-000001:note:0',
            at_ms=1791325659000, text=case['text'], harness_session='codex:writer-fixture',
            harness_session_source='CODEX_THREAD_ID')])
        self.assertEqual(parsed['cleanup'], [])
        self.assertEqual(parsed['commits'], [])
        self.assertEqual(parsed['notes'][0]['text'], case['text'])

    def test_checkpoint_order_dates_and_branch_notes(self):
        notes = [dict(text='retention checkpoint: observed 2000-01-01T00:00:00Z on ' + host, **date)
                 for host, date in [('host-a', {'at': '2026-10-06T22:27:39Z'}),
                                    ('host-b', {'at': '2026-10-06T22:27:40Z'}),
                                    ('host-a', {}), ('host-b', {'at': 'invalid'})]]
        parsed = _assertions.parse_notes(dict(id='demo-000001', notes=notes))
        self.assertEqual([c['at_ms'] for c in parsed.get('checkpoints', [])],
                         [1791325659000, 1791325660000, None, None])
        self.assertEqual([c['source'] for c in parsed['checkpoints']],
                         [f'task:demo-000001:note:{i}' for i in range(4)])
        self.assertEqual([c['text'] for c in parsed['checkpoints']], [n['text'] for n in notes])
        branch = 'Preservation branch refs/heads/keep protects ' + 'a'*40 + '; owner task:demo-000002; trigger after integration'
        parsed = _assertions.parse_notes(task(branch))
        self.assertEqual(parsed['checkpoints'], [])
        self.assertEqual(parsed['retained'], [])
        self.assertEqual(parsed['notes'][0]['text'], branch)
        self.assertEqual([c['kind'] for c in parsed['commits']], ['reference'])
        bad = record(); bad['kind'] = 'branch'
        self.assertIn('invalid_kind', _assertions.parse_notes(task(retained(bad)))['retained'][0]['errors'])
        for text in ['"retention checkpoint: example"', '> retention checkpoint: example',
                     '```text\nretention checkpoint: example\n```']:
            self.assertEqual(_assertions.parse_notes(task(text))['checkpoints'], [])
        good = record(); item = _assertions.parse_notes(task(retained(good)))['retained'][0]
        self.assertTrue(item['valid']); self.assertEqual(item['record'], good)

    def test_checkpoint_preserves_recorded_stamps(self):
        for fields in [{}, {'harness_session': 'codex:fixture', 'harness_session_source': 'CODEX_THREAD_ID'},
                       {'harness_session': None, 'harness_session_source': 'unresolved'},
                       {'harness_session': 'UNNORMALIZED', 'harness_session_source': None}]:
            original = dict(text='retention checkpoint: incomplete', by='codex:misleading', **fields)
            parsed = _assertions.parse_notes(dict(id='demo-000001', notes=[original]))
            self.assertEqual(len(parsed.get('checkpoints', [])), 1)
            for key in ('harness_session', 'harness_session_source'):
                self.assertEqual(parsed['checkpoints'][0][key], fields.get(key))
            self.assertEqual(parsed['notes'][0]['by'], original['by'])

    def test_historical_same_note_resolution_and_order(self):
        p = _assertions.parse_notes(ANCHOR)
        self.assertEqual([x['kind'] for x in p['cleanup']], ['completed', 'blocker_resolved'])
        self.assertEqual(p['cleanup'][0]['source'], 'task:mind6-b81107:note:0')
        self.assertEqual(p['notes'][0]['text'], ANCHOR['notes'][0]['text'])
        self.assertEqual(p['cleanup'][0]['at_ms'], 1791325659000)
        p = _assertions.parse_notes(task('Cleanup: blocked.', 'Cleanup deferred.', 'Cleanup retained.'))
        self.assertEqual([x['kind'] for x in p['cleanup']], ['blocked', 'deferred', 'retained'])
        self.assertEqual([x['source'] for x in p['notes']], [f'task:demo-000001:note:{i}' for i in range(3)])

    def test_nonaffirmative_clauses_do_not_become_facts(self):
        for text in ['Cleanup not completed; prior blocker is not cleared',
                     'If cleanup completed, blocker cleared', 'Cleanup completed?',
                     'Example: "Cleanup completed"', 'will land abcdef1',
                     'not merged abcdef1', 'Would be merged abcdef1',
                     'Example: merged abcdef1', '`Cleanup completed`',
                     '"merged abcdef1"', 'If removed after review']:
            with self.subTest(text=text):
                p = _assertions.parse_notes(task(text))
                self.assertEqual(p['cleanup'], [])
                self.assertEqual(p['commits'], [])
        for phrase in ['Blocker cleared', 'prior blocker lifted', 'Prior sandbox blocker is cleared']:
            p = _assertions.parse_notes(task('Cleanup completed. ' + phrase + '.'))
            self.assertEqual([x['kind'] for x in p['cleanup']], ['completed', 'blocker_resolved'])
        p = _assertions.parse_notes(task('Cleanup completed; blocker is not cleared'))
        self.assertEqual([x['kind'] for x in p['cleanup']], ['completed'])

    def test_release_purposes_are_about_this_item(self):
        cases = [
            ('Transferred to ops-e40874, which now holds the kept record.', 'transfer', 'ops-e40874'),
            ('Verified alias replacement after checking both locations.', 'alias', None),
            ('Alias replacement', 'alias', None),
            ('Removed after review', 'disposal', None),
            ('worktree and task branch removed after checks', 'disposal', None),
            ('Deleted after verified attachment', 'disposal', None),
            ('Discarded cache', 'disposal', None),
            ('Moved to ".worktrees/new"', 'move', '.worktrees/new'),
            ('Moved from ".worktrees/old" to ".worktrees/new"', 'move', '.worktrees/new'),
            ('Attached to demo-000002 as sample.txt', 'attachment', 'demo-000002'),
            ('Attached under sample.txt', 'attachment', 'sample.txt'),
            ('Removed with the worktree; ledger attached as execution-ledger-portable.md '
             '(raw copy held by ops-e40874), review and API reports attached.', 'disposal', None),
            ('Merged locally into main at 7a8088e', 'unknown', None),
            ('Another report attached; pending removal', 'unknown', None),
            ('Not removed', 'unknown', None),
        ]
        for purpose, kind, target in cases:
            r = record(); r.update(state='released', purpose=purpose, next_owner='none', cleanup_trigger='none')
            with self.subTest(purpose=purpose):
                p = _assertions.parse_notes(task(retained(r)))['retained'][0]
                self.assertEqual((p['release_kind'], p['target']), (kind, target))
                self.assertEqual(p['record'], r)
        r.update(purpose='Transferred to ops-e40874; removed after review')
        p = _assertions.parse_notes(task(retained(r)))['retained'][0]
        self.assertEqual(p['release_kind'], 'unknown')
        self.assertIn('conflicting_release', p['errors'])

    def test_retention_validation_preserves_bad_records(self):
        good = record()
        self.assertTrue(_assertions.parse_notes(task(retained(good)))['retained'][0]['valid'])
        for fields in [{'host': ''}, {'kind': 'process'}, {'verification': 'yes'},
                       {'next_owner': 'task:bad'}, {'next_owner': 'session:uuid'},
                       {'cleanup_trigger': ''}, {'next_owner': 'user'},
                       {'kind': 'evidence', 'sha256': 'a' * 63},
                       {'kind': 'scratch', 'manifest': None, 'sha256': 'a' * 64},
                       {'verification': 'unknown'}, {'state': 'released'}]:
            with self.subTest(fields=fields):
                r = {**good, **fields}
                p = _assertions.parse_notes(task(retained(r)))['retained'][0]
                self.assertFalse(p['valid'])
                self.assertTrue(p['errors'])
                self.assertEqual(p['record'], r)
        for field in good:
            r = good.copy(); del r[field]
            self.assertFalse(_assertions.parse_notes(task(retained(r)))['retained'][0]['valid'])
        for r in [{**good, 'next_owner': 'user', 'handoff': 'Agreed in task note; user reviews'},
                  {**good, 'next_owner': 'session:codex:12345678-1234-1234-1234-123456789abc'},
                  {**good, 'kind': 'evidence', 'sha256': 'a' * 64},
                  {**good, 'kind': 'scratch', 'manifest': '$WORK_ROOT/demo/manifest.json', 'sha256': 'b' * 64},
                  {**good, 'kind': 'scratch', 'verification': 'unknown', 'verification_action': 'Inspect contents', 'sha256': None, 'manifest': None}]:
            self.assertTrue(_assertions.parse_notes(task(retained(r)))['retained'][0]['valid'], r)
        for text in ['retained: {bad', 'retained: []']:
            p = _assertions.parse_notes(task(text))['retained'][0]
            self.assertFalse(p['valid'])
            self.assertIn('raw', p)

    def test_corpus_commit_forms_references_lists_spans_and_targets(self):
        cases = [
            ('archive replay landed on main (merge 1fcd58c)', ['1fcd58c'], 'main'),
            ('integration: locally merged as 9eb4f982cd60c70d6494c3278caec0cc805108ec', ['9eb4f982cd60c70d6494c3278caec0cc805108ec'], None),
            ('locally integrated a81657b', ['a81657b'], None),
            ('fast-forwarded to 8c8c201', ['8c8c201'], None),
            ('record-home implementation landed in c30bec2..323b1ed', ['323b1ed'], None),
            ('Tasks 1+2 landed (59b179b, 389fbb9)', ['59b179b', '389fbb9'], None),
            ('landed at abcdef1', ['abcdef1'], None),
            ('landed as abcdef1', ['abcdef1'], None),
            ('Merged locally into main at 7a8088e', ['7a8088e'], 'main'),
        ]
        for text, shas, target in cases:
            with self.subTest(text=text):
                p = _assertions.parse_notes(task(text))['commits']
                integrations = [x for x in p if x['kind'] == 'integration']
                self.assertEqual([x['sha'] for x in integrations], shas)
                self.assertEqual([x['target_ref'] for x in integrations], [target] * len(shas))
        span = _assertions.parse_notes(task(cases[4][0]))['commits'][0]
        self.assertEqual((span['range_start'], span['range_end']), ('c30bec2', '323b1ed'))
        for text, kind in [('worktree at (abcdef1)', 'reference'),
                           ('Implementation commit `abcdef1`', 'implementation'),
                           ('Implemented at abcdef1', 'implementation')]:
            p = _assertions.parse_notes(task(text))['commits']
            self.assertEqual([(x['sha'], x['kind']) for x in p], [('abcdef1', kind)])
        for text in ['baseline abcdef1', 'upstream abcdef1', 'plan frozen at abcdef1',
                     'spec review abcdef1', 'review document abcdef1', 'digest ' + 'a'*64,
                     'uuid 12345678-1234-1234-1234-123456789abc']:
            self.assertEqual(_assertions.parse_notes(task(text))['commits'], [], text)

    def test_released_purpose_also_supplies_commit_evidence(self):
        r = record(); r.update(state='released', next_owner='none', cleanup_trigger='none',
                              purpose='Merged locally into main at 7a8088e; removed after checks')
        p = _assertions.parse_notes(task(retained(r)))
        self.assertEqual(p['retained'][0]['release_kind'], 'disposal')
        self.assertEqual(p['commits'][0]['kind'], 'integration')
        self.assertEqual(p['commits'][0]['source'], 'task:demo-000001:note:0')

    def test_review_nonaffirmative_forms_remain_original_evidence(self):
        for text in ["We haven't merged abcdef1 into main", "We haven’t merged abcdef1 into main",
                     'Once merged abcdef1 into main, cleanup can begin', '> merged abcdef1 into main',
                     "Cleanup completed wasn't true", 'Examples: merged abcdef1',
                     '```sh\nmerged abcdef1 into main\n```']:
            with self.subTest(text=text):
                parsed = _assertions.parse_notes(task(text))
                self.assertEqual(parsed['commits'], [])
                self.assertEqual(parsed['cleanup'], [])
                self.assertEqual(parsed['notes'][0]['text'], text)

    def test_review_release_forms_use_the_same_affirmative_boundary(self):
        for purpose in ['Transferred to demo-000002? Verify this first.',
                        'Transferred to demo-000002 if approved',
                        'Moved to ".worktrees/new" if approved',
                        'Attached to demo-000002 as report.txt?', '> Removed after review',
                        "Removed wasn't accurate"]:
            r = record(); r.update(state='released', next_owner='none', cleanup_trigger='none', purpose=purpose)
            parsed = _assertions.parse_notes(task(retained(r)))['retained'][0]
            self.assertEqual(parsed['release_kind'], 'unknown', purpose)
        # Literal path contents are data, not a hypothetical clause or a question.
        r.update(purpose='Moved to ".worktrees/if approved?"')
        parsed = _assertions.parse_notes(task(retained(r)))['retained'][0]
        self.assertEqual((parsed['release_kind'], parsed['target']), ('move', '.worktrees/if approved?'))

    def test_review_multiline_context_is_not_affirmative_evidence(self):
        examples = ['If approved:\nmerged abcdef1 into main',
                    '````markdown\n```text\nmerged abcdef1 into main\n```\n````',
                    '~~~~text\n~~~\nmerged abcdef1 into main\n~~~\n~~~~',
                    '> Claimed earlier:\nmerged abcdef1 into main']
        for text in examples:
            with self.subTest(text=text):
                self.assertEqual(_assertions.parse_notes(task(text))['commits'], [])
        for purpose in ['If approved:\nTransferred to demo-000002',
                        '> Claimed earlier:\nRemoved after review']:
            r = record(); r.update(state='released', next_owner='none', cleanup_trigger='none', purpose=purpose)
            self.assertEqual(_assertions.parse_notes(task(retained(r)))['retained'][0]['release_kind'], 'unknown')
        # A blank line ends conservative paragraph context; independent assertions survive.
        text = '> Example:\nmerged abcdef1 into main\n\nmerged abcdef2 into main'
        self.assertEqual([c['sha'] for c in _assertions.parse_notes(task(text))['commits']], ['abcdef2'])

    def test_review_independent_multiline_cleanup_statements_survive(self):
        for phrase, kind in [('Cleanup retained for follow-up', 'retained'),
                             ('Cleanup blocked by filesystem permissions', 'blocked')]:
            with self.subTest(phrase=phrase):
                text = 'Merged abcdef1 into main\n' + phrase
                parsed = _assertions.parse_notes(task(text))
                self.assertEqual([c['kind'] for c in parsed['cleanup']], [kind])
                self.assertEqual([c['kind'] for c in parsed['commits']], ['integration'])

    def test_review_wrapped_triggers_and_prefixed_context(self):
        for word in ('retained', 'deferred'):
            text = 'Cleanup ' + word + '\nuntil follow-up is complete'
            with self.subTest(word=word):
                self.assertEqual([c['kind'] for c in _assertions.parse_notes(task(text))['cleanup']], [word])
        for prefix in ('Only if approved:', 'Example:', 'Maybe', 'Only if approved'):
            r = record(); r.update(state='released', next_owner='none', cleanup_trigger='none',
                                   purpose=prefix + '\nTransferred to demo-000002')
            with self.subTest(prefix=prefix, evidence='integration'):
                self.assertEqual(_assertions.parse_notes(task(prefix + '\nMerged abcdef1 into main'))['commits'], [])
            with self.subTest(prefix=prefix, evidence='release'):
                self.assertEqual(_assertions.parse_notes(task(retained(r)))['retained'][0]['release_kind'], 'unknown')
        r.update(purpose='Transferred to demo-000002\nif approved')
        self.assertEqual(_assertions.parse_notes(task(retained(r)))['retained'][0]['release_kind'], 'unknown')

    def test_review_future_actions_are_independent_but_following_conditions_qualify(self):
        for word in ('retained', 'deferred', 'blocked'):
            action = 'Will retry after repair' if word == 'blocked' else 'Will remove after follow-up'
            statement = 'Cleanup ' + word + ' for follow-up'
            for text in (statement + '. ' + action + '.', statement + '\n' + action,
                         action + '. ' + statement, action + '\n' + statement,
                         statement + '\nWill remove only if approved'):
                with self.subTest(text=text):
                    self.assertEqual([c['kind'] for c in _assertions.parse_notes(task(text))['cleanup']], [word])
        for condition in ('if approved', 'only if approved', 'but only if approved'):
            with self.subTest(condition=condition, evidence='integration'):
                self.assertEqual(_assertions.parse_notes(task('Merged abcdef1 into main\n' + condition))['commits'], [])
            r = record(); r.update(state='released', next_owner='none', cleanup_trigger='none',
                                   purpose='Transferred to demo-000002\n' + condition)
            with self.subTest(condition=condition, evidence='release'):
                self.assertEqual(_assertions.parse_notes(task(retained(r)))['retained'][0]['release_kind'], 'unknown')

    def test_uncertainty_survives_wrapping_and_conditional_semicolons(self):
        for prefix in ('We may have', 'We might have', 'Perhaps we', 'Perhaps after review', 'It is possible we'):
            for separator in (' ', '\n'):
                text = prefix + separator + 'merged abcdef1 into main.'
                with self.subTest(text=text):
                    self.assertEqual(_assertions.parse_notes(task(text))['commits'], [])
                r = record(); r.update(state='released', next_owner='none', cleanup_trigger='none',
                                       purpose=prefix + separator + 'Transferred to demo-000002')
                with self.subTest(purpose=r['purpose']):
                    self.assertEqual(_assertions.parse_notes(task(retained(r)))['retained'][0]['release_kind'], 'unknown')
        for condition in ('if approved', 'only if approved', 'but only if approved'):
            with self.subTest(condition=condition, evidence='integration'):
                self.assertEqual(_assertions.parse_notes(task('Merged abcdef1 into main; ' + condition))['commits'], [])
            r.update(purpose='Transferred to demo-000002; ' + condition)
            with self.subTest(condition=condition, evidence='transfer'):
                self.assertEqual(_assertions.parse_notes(task(retained(r)))['retained'][0]['release_kind'], 'unknown')

    def test_independent_future_actions_preserve_explicit_cleanup_intent(self):
        for action in ('Will remove after follow-up', 'We will retry after repair',
                       'Will review the result', 'We may inspect the files', 'We will reapply'):
            for separator in ('\n', '; ', '. '):
                text = action + separator + 'Cleanup retained for follow-up'
                with self.subTest(text=text):
                    self.assertEqual([c['kind'] for c in _assertions.parse_notes(task(text))['cleanup']], ['retained'])

    def test_modal_continuation_does_not_qualify_a_later_independent_sentence(self):
        text = 'We may have\nmerged abcdef1 into main. Cleanup retained for follow-up.'
        parsed = _assertions.parse_notes(task(text))
        self.assertEqual(parsed['commits'], [])
        self.assertEqual([c['kind'] for c in parsed['cleanup']], ['retained'])

    def test_complete_uncertain_assertions_do_not_swallow_independent_retention(self):
        for phrase in ('We may have merged abcdef1 into main', 'Perhaps we merged abcdef1 into main',
                       'It is possible we merged abcdef1 into main'):
            text = phrase + '\nCleanup retained for follow-up'
            with self.subTest(text=text):
                parsed = _assertions.parse_notes(task(text))
                self.assertEqual(parsed['commits'], [])
                self.assertEqual([c['kind'] for c in parsed['cleanup']], ['retained'])

    def test_trailing_conditions_skip_empty_semicolon_newline_clauses(self):
        for separator in (';\n', '; \n', ';\n  '):
            with self.subTest(separator=separator):
                text = 'Merged abcdef1 into main' + separator + 'if approved'
                self.assertEqual(_assertions.parse_notes(task(text))['commits'], [])
                r = record(); r.update(state='released', next_owner='none', cleanup_trigger='none',
                                       purpose='Transferred to demo-000002' + separator + 'if approved')
                self.assertEqual(_assertions.parse_notes(task(retained(r)))['retained'][0]['release_kind'], 'unknown')
        for boundary in (';\n\n', '.\n'):
            self.assertEqual([c['sha'] for c in _assertions.parse_notes(task(
                'Merged abcdef1 into main' + boundary + 'if approved'))['commits']], ['abcdef1'])

    def test_ordinary_future_verbs_do_not_qualify_following_cleanup(self):
        for action, statement, want in [
                ('We will wait for review', 'Cleanup retained for follow-up', 'retained'),
                ('Will recheck after repair', 'Cleanup blocked by permissions', 'blocked'),
                ('We will try again later', 'Cleanup deferred until follow-up', 'deferred')]:
            for separator in ('\n', '; ', '. '):
                with self.subTest(action=action, separator=separator):
                    text = action + separator + statement
                    self.assertEqual([c['kind'] for c in _assertions.parse_notes(task(text))['cleanup']], [want])

    def test_complete_conditional_future_actions_preserve_prior_facts(self):
        for statement, action, want in [
                ('Cleanup retained for follow-up', 'if approved, we will remove the worktree', 'retained'),
                ('Cleanup blocked by permissions', 'once access returns, we will retry', 'blocked')]:
            with self.subTest(statement=statement):
                text = statement + '; ' + action
                self.assertEqual([c['kind'] for c in _assertions.parse_notes(task(text))['cleanup']], [want])
        text = 'Merged abcdef1 into main; if approved, we will remove the worktree'
        self.assertEqual([c['sha'] for c in _assertions.parse_notes(task(text))['commits']], ['abcdef1'])

    def test_fragment_context_ends_at_completed_assertion_but_label_scope_remains(self):
        text = 'Perhaps we\nmerged abcdef1 into main; Cleanup retained for follow-up'
        parsed = _assertions.parse_notes(task(text))
        self.assertEqual(parsed['commits'], [])
        self.assertEqual([c['kind'] for c in parsed['cleanup']], ['retained'])
        parsed = _assertions.parse_notes(task('Example:\nmerged abcdef1 into main; Cleanup retained for follow-up'))
        self.assertEqual((parsed['commits'], parsed['cleanup']), ([], []))

    def test_modal_adverbs_do_not_complete_unfinished_auxiliary_clauses(self):
        for prefix in ('We may now have', 'We might actually have', 'We may previously have'):
            for separator in (' ', '\n'):
                with self.subTest(prefix=prefix, separator=separator):
                    self.assertEqual(_assertions.parse_notes(task(prefix + separator + 'merged abcdef1 into main'))['commits'], [])
                    r = record(); r.update(state='released', next_owner='none', cleanup_trigger='none',
                                           purpose=prefix + separator + 'Transferred to demo-000002')
                    self.assertEqual(_assertions.parse_notes(task(retained(r)))['retained'][0]['release_kind'], 'unknown')

    def test_conditional_colon_scope_survives_a_complete_future_expression(self):
        prefix = 'If approved, we will record:\n'
        for body in ('Merged abcdef1 into main', 'Cleanup retained for follow-up', 'Cleanup blocked by permissions'):
            with self.subTest(body=body):
                parsed = _assertions.parse_notes(task(prefix + body))
                self.assertEqual((parsed['commits'], parsed['cleanup']), ([], []))
        r = record(); r.update(state='released', next_owner='none', cleanup_trigger='none',
                               purpose=prefix + 'Transferred to demo-000002')
        self.assertEqual(_assertions.parse_notes(task(retained(r)))['retained'][0]['release_kind'], 'unknown')
        text = prefix + 'Merged abcdef1 into main\n\nCleanup retained for follow-up'
        self.assertEqual([c['kind'] for c in _assertions.parse_notes(task(text))['cleanup']], ['retained'])

    def test_wrapped_predicates_complete_before_independent_cleanup_statements(self):
        cases = [('We will remove what we have\nCleanup retained for follow-up', 'retained'),
                 ('We will\nwait for review\nCleanup retained for follow-up', 'retained'),
                 ('We may have\nwaited for review; Cleanup retained for follow-up', 'retained'),
                 ('We will\nretry after repair\nCleanup blocked by permissions', 'blocked'),
                 ('Cleanup retained for follow-up; if approved, we will\nremove the worktree', 'retained'),
                 ('Cleanup retained for follow-up; once approved, remove the worktree', 'retained')]
        for text, want in cases:
            with self.subTest(text=text):
                self.assertEqual([c['kind'] for c in _assertions.parse_notes(task(text))['cleanup']], [want])

    def test_evidence_label_uncertainty_reaches_its_wrapped_operand(self):
        for prefix in ('Maybe implementation commit', 'Perhaps implemented at'):
            with self.subTest(prefix=prefix):
                self.assertEqual(_assertions.parse_notes(task(prefix + '\nabcdef1'))['commits'], [])
        parsed = _assertions.parse_notes(task('Implementation commit\nabcdef1'))
        self.assertEqual([(c['kind'], c['sha']) for c in parsed['commits']], [('implementation', 'abcdef1')])

    def test_wrapping_boundaries_do_not_change_uncertainty_or_independent_plans(self):
        for original in ('We may now have merged abcdef1 into main',
                         'We might actually have merged abcdef1 into main',
                         'We may have previously merged abcdef1 into main',
                         'We may have often merged abcdef1 into main',
                         'We may have really merged abcdef1 into main',
                         'We may have simply merged abcdef1 into main',
                         'We may in fact have merged abcdef1 into main',
                         'Maybe implementation commit abcdef1',
                         'We will remove abcdef1 after checks',
                         'We will inspect implementation commit abcdef1'):
            words = original.split()
            variants = [' '.join(words[:i]) + '\n' + ' '.join(words[i:]) for i in range(1, len(words))]
            variants.append('\n'.join(words))
            for text in variants:
                with self.subTest(text=text):
                    self.assertEqual(_assertions.parse_notes(task(text))['commits'], [])
        for original in ('We will wait for review', 'We will reply later', 'We will reapply', 'We will fly north',
                         'We will in fact wait for review', 'We will remove if approved',
                         'if approved, we will remove the worktree',
                         'once approved, remove the worktree'):
            words = original.split()
            for i in range(1, len(words)):
                action = ' '.join(words[:i]) + '\n' + ' '.join(words[i:])
                text = 'Cleanup retained for follow-up; ' + action
                with self.subTest(text=text):
                    self.assertEqual([c['kind'] for c in _assertions.parse_notes(task(text))['cleanup']], ['retained'])

    def test_midparagraph_conditional_introduction_keeps_its_scope(self):
        text = 'Status recorded; If approved, we will record:\nMerged abcdef1 into main; Cleanup retained for follow-up'
        parsed = _assertions.parse_notes(task(text))
        self.assertEqual((parsed['commits'], parsed['cleanup']), ([], []))

    def test_repeated_modifiers_remain_a_bounded_uncertain_continuation(self):
        program = ("import json; from obs.cleanup._assertions import parse_notes; "
                   "text='We may '+'probably '*32+'\\nmerged abcdef1 into main'; "
                   "print(json.dumps(parse_notes({'id':'demo-000001','notes':[{'text':text}]})))")
        with tempfile.TemporaryDirectory() as home:
            env = {'PATH': os.defpath, 'HOME': home}
            result = subprocess.run([sys.executable, '-B', '-c', program], env=env,
                                    cwd=Path(__file__).resolve().parents[2] / 'src', timeout=3,
                                    text=True, capture_output=True, check=True)
        self.assertEqual(json.loads(result.stdout)['commits'], [])

    def test_irregular_adverbs_cannot_complete_an_open_auxiliary(self):
        for prefix in ('We may well have', 'We might even have', 'We may have even', 'We may seldom have'):
            words = prefix.split()
            for i in range(1, len(words) + 1):
                head = (' '.join(words[:i]) + '\n' + ' '.join(words[i:])).strip()
                with self.subTest(head=head):
                    self.assertEqual(_assertions.parse_notes(task(head + '\nmerged abcdef1 into main'))['commits'], [])
                    r = record(); r.update(state='released', next_owner='none', cleanup_trigger='none',
                                           purpose=head + '\nTransferred to demo-000002')
                    self.assertEqual(_assertions.parse_notes(task(retained(r)))['retained'][0]['release_kind'], 'unknown')
        for action in ('We will even the load', 'We will still the motion'):
            self.assertEqual([c['kind'] for c in _assertions.parse_notes(task(action + '\nCleanup retained'))['cleanup']], ['retained'])

    def test_parenthetical_conditional_suffixes_are_not_consequents(self):
        for suffix in ('if approved, of course', 'if approved, with permission'):
            with self.subTest(suffix=suffix):
                self.assertEqual(_assertions.parse_notes(task('Merged abcdef1 into main; ' + suffix))['commits'], [])
                self.assertEqual(_assertions.parse_notes(task(suffix + '\nMerged abcdef1 into main'))['commits'], [])
                r = record(); r.update(state='released', next_owner='none', cleanup_trigger='none',
                                       purpose='Transferred to demo-000002; ' + suffix)
                self.assertEqual(_assertions.parse_notes(task(retained(r)))['retained'][0]['release_kind'], 'unknown')

    def test_explicit_factual_assertions_end_future_operand_scope(self):
        for separator in ('\n', '; '):
            for statement, kind in [('Merged abcdef1 into main', 'integration'),
                                    ('The change was implemented at abcdef1', 'implementation'),
                                    ('The change was implemented at\nabcdef1', 'implementation')]:
                with self.subTest(separator=separator, statement=statement):
                    text = 'We will check what landed' + separator + statement
                    self.assertEqual([(c['kind'], c['sha']) for c in _assertions.parse_notes(task(text))['commits']], [(kind, 'abcdef1')])

    def test_split_cleanup_markers_bind_their_state_and_trigger(self):
        for state in ('blocked', 'completed', 'deferred', 'retained'):
            for separator in ('\n', ':\n'):
                with self.subTest(state=state, separator=separator):
                    self.assertEqual([c['kind'] for c in _assertions.parse_notes(task('Cleanup' + separator + state + ' for follow-up'))['cleanup']], [state])
        for state in ('blocked', 'deferred', 'retained'):
            self.assertEqual([c['kind'] for c in _assertions.parse_notes(task('Cleanup\n' + state + ' until follow-up'))['cleanup']], [state])

    def test_post_auxiliary_irregular_modifiers_preserve_uncertainty(self):
        for adverb in ('indeed', 'almost', 'quite', 'rather'):
            for prefix in (f'We may have {adverb}', f'We may {adverb} have'):
                words = prefix.split()
                for i in range(1, len(words) + 1):
                    head = (' '.join(words[:i]) + '\n' + ' '.join(words[i:])).strip()
                    with self.subTest(head=head):
                        self.assertEqual(_assertions.parse_notes(task(head + '\nMerged abcdef1 into main'))['commits'], [])
                        r = record(); r.update(state='released', next_owner='none', cleanup_trigger='none',
                                               purpose=head + '\nTransferred to demo-000002')
                        self.assertEqual(_assertions.parse_notes(task(retained(r)))['retained'][0]['release_kind'], 'unknown')

    def test_verbal_implementation_assertions_are_assembled_before_future_scope(self):
        for auxiliary in ('was', 'were', 'has been', 'had been', 'is now'):
            original = f'The change {auxiliary} implemented at abcdef1'
            words = original.split()
            variants = [' '.join(words[:i]) + '\n' + ' '.join(words[i:]) for i in range(1, len(words))]
            variants += [original, '\n'.join(words)]
            for assertion in variants:
                with self.subTest(assertion=assertion):
                    text = 'We will inspect the files\n' + assertion
                    self.assertEqual([(c['kind'], c['sha']) for c in _assertions.parse_notes(task(text))['commits']], [('implementation', 'abcdef1')])

    def test_modifier_only_tails_cannot_complete_a_modal_predicate(self):
        for tail in ('almost certainly', 'indeed already', 'well indeed', 'even almost certainly',
                     'still not quite', 'almost certainly already', 'rather quite probably'):
            original = 'We may have ' + tail
            words = original.split()
            variants = [' '.join(words[:i]) + '\n' + ' '.join(words[i:]) for i in range(1, len(words))]
            variants += [original, '\n'.join(words)]
            for prefix in variants:
                with self.subTest(prefix=prefix):
                    self.assertEqual(_assertions.parse_notes(task(prefix + '\nMerged abcdef1 into main'))['commits'], [])
                    r = record(); r.update(state='released', next_owner='none', cleanup_trigger='none',
                                           purpose=prefix + '\nTransferred to demo-000002')
                    self.assertEqual(_assertions.parse_notes(task(retained(r)))['retained'][0]['release_kind'], 'unknown')
