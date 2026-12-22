package launch

import (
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
}
