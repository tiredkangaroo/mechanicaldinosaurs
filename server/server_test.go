package server

import (
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/labstack/echo/v4"
)

func TestNetworkLogRequest(t *testing.T) {
	e := echo.New()
	want := NetworkLogReq{Boot: "b1", After: 1<<63 + 1}
	Handle(e.Group(""), GetNetworkLogRequest, func(_ echo.Context, req NetworkLogReq) (*NetworkLog, error) {
		if req != want { // it's in the body of a GET request
			t.Errorf("got %+v", req)
		}
		return &NetworkLog{Next: req.After, Records: []NetworkRecord{{Port: 443}}}, nil
	})
	daemon := httptest.NewServer(e)
	defer daemon.Close()
	log, err := Call(GetNetworkLogRequest, strings.TrimPrefix(daemon.URL, "http://"), want, "")
	if err != nil || log.Next != want.After || log.Records[0].Port != 443 {
		t.Errorf("got %+v, %v", log, err)
	}

	// the automation engine tells older daemons by this
	old := httptest.NewServer(echo.New())
	defer old.Close()
	if _, err := Call(GetNetworkLogRequest, strings.TrimPrefix(old.URL, "http://"), want, ""); err == nil || !strings.Contains(err.Error(), "status 404") {
		t.Errorf("got %v", err)
	}
}
