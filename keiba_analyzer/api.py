from pathlib import Path

from fastapi import FastAPI, HTTPException

from .storage import partition, summary


def create_app(root: Path) -> FastAPI:
    app = FastAPI(title="KeibaAnalyzer")

    @app.get("/healthz")
    def health():
        return {"status": "ok"}

    @app.get("/results/{year}")
    def results(year: int):
        months = []
        for month in range(1, 13):
            path = partition(root, year, month)
            if path.is_file():
                months.append(summary(path))
        if not months:
            raise HTTPException(404, "Year not collected")
        return {
            "year": year,
            "races": sum(m["races"] for m in months),
            "months": months,
        }

    return app
