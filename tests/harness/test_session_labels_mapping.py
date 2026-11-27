"""Session intent and outcome labels on normalized Claude Code events."""
import unittest

from obs.harness import index
from support.harness_metadata import DECLARATIONS
from harness.test_additional_mapping import event, response


def user(text, offset, *, marker=None, meta=False):
    value = event(offset=offset)
    value['message'].update(text=text, joined_nonempty=bool(text), joined_bytes=len(text))
    origin = value['message']['origin']
    if marker is not None:
        origin['markers'] = [{'name': 'command_name', 'lead': marker, 'joined': marker}]
        origin['unrecognized_tag'] = {'lead': marker == 'inside', 'joined': marker == 'inside'}
    if meta:
        origin['flags'] = ['meta']
    return value


def assistant(text, offset):
    value = event(response=response(f'r{offset}'), offset=offset)
    value['message']['blocks'] = [{'text': text}]
    return value


class SessionLabelMappingTests(unittest.TestCase):
    def rows(self, *events):
        declaration = DECLARATIONS['claude-code']
        state = {}
        for value in events:
            list(index._map(value, state, harness='claude-code', declaration=declaration))
        list(index._finish(state))
        adapter = index.IndexAdapter(None, None, declaration=declaration)
        adapter.harness = 'claude-code'
        return adapter.session_rows({'consumer': state})

    def test_a_command_record_after_clear_opens_the_session(self):
        [row] = self.rows(
            user('<command-name>/clear</command-name>\n<command-args></command-args>', 0, marker='start'),
            user('<command-message>scope</command-message>\n<command-name>/scope</command-name>', 10,
                 marker='inside'),
            user('Base directory for this skill: /h/.claude/skills/scope', 20, meta=True),
            assistant('Scoped two ideas; the queue is empty.', 30),
            user('Drops approved', 40),
            assistant('Dropped obs-123456 as approved.', 50))
        self.assertEqual((row['human_turns'], row['intent'], row['outcome']), (1, 'scope', 'dropped'))

    def test_the_first_human_turn_opens_a_session_without_commands(self):
        [row] = self.rows(user("Let's take obs-b2cedd", 0), assistant('obs-b2cedd is done and merged.', 10),
                          user('Thanks', 20))
        self.assertEqual((row['intent'], row['outcome']), ('take', 'done'))

    def test_reader_state_saved_before_the_labels_gives_unknown_labels(self):
        # The spend readers keep session state across runs; old sessions lack the label keys.
        declaration = DECLARATIONS['claude-code']
        state = {}
        for value in (user("Let's take obs-b2cedd", 0), assistant('Done.', 10)):
            list(index._map(value, state, harness='claude-code', declaration=declaration))
        session = next(iter(state['sessions'].values()))
        del session['intent'], session['outcome']
        list(index._map(user('Thanks', 20), state, harness='claude-code', declaration=declaration))
        adapter = index.IndexAdapter(None, None, declaration=declaration)
        adapter.harness = 'claude-code'
        [row] = adapter.session_rows({'consumer': state})
        self.assertEqual((row['human_turns'], row['intent'], row['outcome']), (2, None, None))

    def test_a_session_without_an_opening_or_reply_is_labelled_none(self):
        [row] = self.rows(user('<command-name>/clear</command-name>', 0, marker='start'))
        self.assertEqual((row['human_turns'], row['intent'], row['outcome']), (0, 'none', 'none'))


if __name__ == '__main__':
    unittest.main()
