package services

import (
	"net/http"
	"strconv"

	"github.com/labstack/echo/v4"
	"github.com/tiredkangaroo/mechanicaldinosaurs/server"
)

// RegisterRoutes adds the endpoints the console manages services with.
func RegisterRoutes(api *echo.Group, m *Manager) {
	router := api.Group("", func(next echo.HandlerFunc) echo.HandlerFunc {
		return func(c echo.Context) error {
			if !m.available() {
				return c.JSON(http.StatusServiceUnavailable, map[string]string{"error": "this machine doesn't use systemd"})
			}
			return next(c)
		}
	})

	server.Handle(router, server.ListServicesRequest, func(c echo.Context, _ struct{}) (*[]server.Service, error) {
		list, err := m.List(c.Request().Context())
		return &list, err
	})
	server.Handle(router, server.GetServiceRequest, func(c echo.Context, _ struct{}) (*server.ServiceDetails, error) {
		return m.Get(c.Request().Context(), c.QueryParam("name"))
	})
	server.Handle(router, server.SaveServiceRequest, func(_ echo.Context, req server.SaveServiceReq) (*server.ServiceDetails, error) {
		return m.Save(req)
	})
	server.Handle(router, server.DeleteServiceRequest, func(_ echo.Context, req server.ServiceTargetReq) (*struct{}, error) {
		return nil, m.Delete(req.Name)
	})
	server.Handle(router, server.ServiceActionRequest, func(_ echo.Context, req server.ServiceActionReq) (*server.ServiceDetails, error) {
		return m.Act(req.Name, req.Action)
	})
	server.Handle(router, server.GetServiceLogsRequest, func(c echo.Context, _ struct{}) (*server.ServiceLogs, error) {
		lines, err := strconv.Atoi(c.QueryParam("lines"))
		if err != nil {
			lines = 200
		}
		return m.Logs(c.Request().Context(), c.QueryParam("name"), lines)
	})
}
