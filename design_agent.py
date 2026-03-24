import os
import re

import requests


class DesignSystemAgent:
    def __init__(self, api_key=None, model="openai/gpt-oss-120b"):
        self.api_key = api_key or os.getenv("GROQ_API_KEY", "").strip()
        self.model = model
        self.api_url = "https://api.groq.com/openai/v1/chat/completions"

    def _clean_html(self, html):
        """Reduce noisy markup before sending it to the model."""
        html = re.sub(r"<(script|noscript|iframe)[^>]*>.*?</\1>", "", html, flags=re.DOTALL)
        html = re.sub(r"<!--.*?-->", "", html, flags=re.DOTALL)
        html = re.sub(r'<path[^>]*d="[^"]{100,}"[^>]*/>', '<path d="[too long]"/>', html)
        return html

    def run(self, html_content, output_path):
        if not self.api_key:
            return False, "GROQ_API_KEY nao configurada."

        cleaned_html = self._clean_html(html_content)
        prompt_text = (
            "You are a Design System Showcase Builder.\n"
            "You are given a reference website HTML:\n"
            f"{cleaned_html}\n\n"
            "Your task is to create one new intermediate HTML file that acts as a living design\n"
            "system + pattern library for this exact design.\n"
            "Generate one single file called: design-system.html and place it in the same folder of\n"
            "the html file.\n"
            "This file must preserve the exact look & behavior of the reference design by\n"
            "reusing the original HTML, CSS classes, animations, keyframes, transitions,\n"
            "effects, and layout patterns, not approximations.\n"
            "Build a single page composed of canonical examples of the design system,\n"
            "organized in sections.\n\n"
            "GOAL\n"
            "HARD RULES (NON-NEGOTIABLE)\n"
            "1. Do not redesign or invent new styles.\n"
            "2. Reuse exact class names, animations, timing, easing, hover/focus states.\n"
            "3. Reference the same CSS/JS assets used by the original.\n"
            "4. If a style/component is not used in the reference HTML, do not add it.\n"
            "5. The file must be self-explanatory by structure (sections = documentation).\n"
            "6. Include a top horizontal nav with anchor links to each section.\n\n"
            "OBJECTIVE\n"
            "The first section MUST be a direct clone of the original Hero.\n"
            "Allowed change (only this):\n"
            "- Replace the hero text content to present the Design System\n"
            "- Keep similar text length and hierarchy\n"
            "Forbidden:\n"
            "- Do not change layout, spacing, alignment, or animations\n"
            "- Do not add or remove elements\n\n"
            "1) Typography\n"
            "Create a Typography section rendered as a spec table / vertical list.\n"
            "Each row MUST contain:\n"
            "- Style name\n"
            "- Live text preview using the exact original HTML element and CSS classes\n"
            "- Font size / line-height label aligned right (format: 40px / 48px)\n\n"
            "Include ONLY styles that exist in the reference HTML, in this order:\n"
            "- Heading 1\n"
            "- Heading 2\n"
            "- Heading 3\n"
            "- Heading 4\n"
            "- Bold L / Bold M / Bold S\n"
            "- Paragraph (larger body, if exists)\n"
            "- Regular L / Regular M / Regular S\n\n"
            "2) Colors & Surfaces\n"
            "3) UI Components\n"
            "4) Layout & Spacing\n"
            "5) Motion & Interaction\n"
            "6) Icons (only if present)\n\n"
            "IMPORTANT: Return ONLY the raw HTML content of the design-system.html file. "
            "No markdown code blocks, no explanations."
        )

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        data = {
            "model": self.model,
            "messages": [
                {
                    "role": "system",
                    "content": "You are a professional web designer and developer assistant.",
                },
                {"role": "user", "content": prompt_text},
            ],
            "temperature": 0.1,
            "max_tokens": 8000,
        }

        try:
            response = requests.post(self.api_url, headers=headers, json=data, timeout=120)
            if response.status_code != 200:
                error_msg = response.text
                try:
                    error_json = response.json()
                    if "error" in error_json:
                        error_msg = error_json["error"].get("message", response.text)
                except Exception:
                    pass
                return False, f"Groq API error ({response.status_code}): {error_msg}"

            result = response.json()
            choices = result.get("choices") or []
            if not choices:
                return False, "Resposta da API sem conteudo utilizavel."

            generated_html = (choices[0].get("message") or {}).get("content", "").strip()
            if not generated_html:
                return False, "A API retornou uma resposta vazia."

            if generated_html.startswith("```html"):
                generated_html = generated_html.split("```html", 1)[1].split("```", 1)[0].strip()
            elif generated_html.startswith("```"):
                generated_html = generated_html.split("```", 1)[1].split("```", 1)[0].strip()

            with open(output_path, "w", encoding="utf-8") as handle:
                handle.write(generated_html)

            return True, "Design system generated successfully using Groq."
        except requests.RequestException as exc:
            return False, f"Unexpected error calling Groq API: {exc}"


if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1:
        html_file = sys.argv[1]
        with open(html_file, "r", encoding="utf-8") as handle:
            content = handle.read()
        agent = DesignSystemAgent()
        success, message = agent.run(content, "design-system.html")
        print(message)
