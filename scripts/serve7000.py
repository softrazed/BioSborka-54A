import api.main as m
m.app.router.on_startup.clear()
import uvicorn
uvicorn.run(m.app, host="0.0.0.0", port=7000)
