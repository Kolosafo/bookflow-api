"""Provider request shape regression; no SDK credentials/network/database required."""
import ast
from pathlib import Path
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]


def load_functions(relative, namespace):
    path = ROOT / relative
    tree = ast.parse(path.read_text())
    definitions = ast.Module(body=[node for node in tree.body if isinstance(node, ast.FunctionDef)], type_ignores=[])
    exec(compile(definitions, str(path), 'exec'), namespace)
    return namespace


class ProviderModelTests(unittest.TestCase):
    def model(self, configured):
        path = ROOT / 'books' / 'AI_MODELS.py'
        tree = ast.parse(path.read_text())
        assignments = ast.Module(body=[node for node in tree.body if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id in {'GEMINI_MODEL', 'DEFAULT_GEMINI_MODEL'} for target in node.targets)], type_ignores=[])
        namespace = {'os': SimpleNamespace(environ=configured)}
        exec(compile(assignments, str(path), 'exec'), namespace)
        return namespace['GEMINI_MODEL']

    def test_supported_default_and_operator_override(self):
        self.assertEqual(self.model({}), 'gemini-3.5-flash-lite')
        self.assertEqual(self.model({'GEMINI_MODEL': '  '}), 'gemini-3.5-flash-lite')
        self.assertEqual(self.model({'GEMINI_MODEL': '  operator-selected-model  '}), 'operator-selected-model')

    def test_summary_and_smart_search_use_central_model_and_end_in_user_turn(self):
        calls = []
        def generate(**kwargs): calls.append(kwargs); return SimpleNamespace(text='{"ok":true}')
        schema = object()
        namespace = {
            'GEMINI_CLIENT': SimpleNamespace(models=SimpleNamespace(generate_content=generate)),
            'GEMINI_MODEL': 'configured-model', 'main_prompt': 'Summary instructions',
            'search_main_prompt': 'Search instructions',
            'keypoints_prompt': lambda title, author: f'{title} by {author}',
            'book_search_prompt': lambda title, author: f'{title} by {author}',
            'BookAnalysisResponse': schema, 'BookSearchResponseFormat': schema,
            'types': SimpleNamespace(HttpOptions=lambda **kwargs: kwargs, HttpRetryOptions=lambda **kwargs: kwargs),
        }
        module = load_functions('books/gemini.py', namespace)
        module['generate_summary_keypoints']('Public domain book', 'Public author')
        module['generate_book_search']('Public domain book', 'Public author')
        self.assertEqual(len(calls), 2)
        for request in calls:
            self.assertEqual(request['model'], 'configured-model')
            self.assertEqual(request['contents'][-1]['role'], 'user')
            self.assertIs(request['config']['response_schema'], schema)
            self.assertEqual(request['config']['response_mime_type'], 'application/json')
            self.assertFalse({'temperature', 'top_p', 'top_k'} & request['config'].keys())

    def test_chat_keeps_typed_question_and_context_without_forbidden_model_prefill(self):
        calls = []
        schema = object()
        namespace = {
            'GEMINI_CLIENT': SimpleNamespace(models=SimpleNamespace(generate_content=lambda **kwargs: calls.append(kwargs) or SimpleNamespace(text='{"text":"ok"}'))),
            'GEMINI_MODEL': 'configured-model', 'ChatResponse': schema,
            'get_bookflow_prompt': lambda *args: '|'.join(args),
        }
        module = load_functions('books/chat_ai/main.py', namespace)
        module['generate_ai_chat']('Synthetic question', 'Public book', 'Author', 'Summary', 'Insights', 'Steps')
        request = calls[0]
        self.assertEqual(request['model'], 'configured-model')
        self.assertEqual(request['contents'][-1]['role'], 'user')
        self.assertEqual(request['contents'][-1]['parts'][0]['text'], 'Synthetic question')
        self.assertIn('Public book', request['contents'][0]['parts'][0]['text'])
        self.assertIs(request['config']['response_schema'], schema)
        self.assertFalse({'temperature', 'top_p', 'top_k'} & request['config'].keys())

    def test_every_generation_call_uses_shared_model_without_stale_literal(self):
        calls = []
        for relative in ['books/gemini.py', 'books/chat_ai/main.py']:
            tree = ast.parse((ROOT / relative).read_text())
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'generate_content':
                    model = next(keyword.value for keyword in node.keywords if keyword.arg == 'model')
                    self.assertIsInstance(model, ast.Name)
                    self.assertEqual(model.id, 'GEMINI_MODEL')
                    calls.append(node)
        self.assertEqual(len(calls), 6)


if __name__ == '__main__': unittest.main()
