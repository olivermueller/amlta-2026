# A FastAPI app that is also an MCP server: every route of the API becomes a tool for LLM agents.
from fastapi import FastAPI
from fastmcp import FastMCP

app = FastAPI(title="Math API")


# 1) The tool: a normal FastAPI route. The operation_id is the name of the tool, the docstring is its description.
@app.post("/add_numbers", operation_id="add_numbers")
async def add_numbers(a: int, b: int):
    """Adds the two numbers a and b."""
    return {"result": a + b}


# 2) Generate the MCP server from the API, and get its web app
mcp = FastMCP.from_fastapi(app=app, name="Math API MCP")
mcp_app = mcp.http_app(path="/mcp")

# 3) One app with both sets of routes
combined_app = FastAPI(
    title="Math API with MCP",
    routes=[*mcp_app.routes, *app.routes],  # the MCP routes and the routes of the API
    lifespan=mcp_app.lifespan,
)

# Now there are:
# - the normal API:  http://127.0.0.1:8000/add_numbers
# - the MCP server:  http://127.0.0.1:8000/mcp

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(combined_app, host="127.0.0.1", port=8000)
