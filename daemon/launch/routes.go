package launch

import (
	"errors"
	"net/http"
	"strconv"

	"github.com/labstack/echo/v4"
	"github.com/tiredkangaroo/mechanicaldinosaurs/server"
)

// RegisterRoutes adds the endpoints the console launches VMs with.
func RegisterRoutes(api *echo.Group, m *Manager) {
	server.Handle(api, server.VMLaunchOptionsRequest, func(echo.Context, struct{}) (*server.VMLaunchOptions, error) {
		options := m.Options()
		return &options, nil
	})
	server.Handle(api, server.LaunchVMRequest, func(_ echo.Context, req server.LaunchVMReq) (*server.VMLaunch, error) {
		return m.Launch(req)
	})
	server.Handle(api, server.ListVMLaunchesRequest, func(echo.Context, struct{}) (*[]server.VMLaunch, error) {
		launches := m.List()
		return &launches, nil
	})
	server.Handle(api, server.GetVMLaunchRequest, func(c echo.Context, _ struct{}) (*server.VMLaunch, error) {
		return m.Get(c.QueryParam("name"))
	})
	server.Handle(api, server.CancelVMLaunchRequest, func(_ echo.Context, req server.VMTargetReq) (*struct{}, error) {
		return nil, m.Cancel(req.Name)
	})
	api.PUT(server.VMLaunchContentPath, func(c echo.Context) error {
		index, err1 := strconv.Atoi(c.QueryParam("file"))
		offset, err2 := strconv.ParseInt(c.QueryParam("offset"), 10, 64)
		if err1 != nil || err2 != nil {
			return c.JSON(400, map[string]string{"error": "file and offset must be whole numbers"})
		}
		uploaded, err := m.WriteUpload(c.QueryParam("name"), index, offset, c.Request().Body)
		if err != nil {
			status := http.StatusInternalServerError
			if e := (server.ErrorResponse{}); errors.As(err, &e) {
				status = e.Status
			}
			return c.JSON(status, map[string]string{"error": err.Error()})
		}
		return c.JSON(200, uploaded)
	})
}
