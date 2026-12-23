from __future__ import annotations

import argparse
import json
from dataclasses import asdict

from app.parsing.image_ocr import ocr_image_text
from app.parsing.portfolio_image import parse_portfolio_text


def main() -> None:
    parser = argparse.ArgumentParser(description="Parse a CK portfolio-update image.")
    parser.add_argument("image", help="Path to the portfolio image")
    parser.add_argument("--text", action="store_true", help="Print OCR text before the parsed holdings")
    args = parser.parse_args()

    ocr_text = ocr_image_text(args.image)
    parsed = parse_portfolio_text(ocr_text)
    if args.text:
        print(ocr_text)
    print(
        json.dumps(
            {
                "complete": parsed.complete,
                "weight_sum": parsed.weight_sum,
                "warnings": parsed.warnings,
                "holdings": [asdict(row) for row in parsed.holdings],
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
