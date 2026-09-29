function get_graph_sales() {
  $.ajax({
    url: window.location.pathname,
    type: 'POST',
    data: {
      action: 'get_graph_sales',
    },
    dataType: 'json',
  })
    .done(function (data) {
      if (!data.hasOwnProperty('error')) {
        $.each(data, function (index, value) {
            graphcolumn.addSeries(value);
        });
        return false;
      }
      message_error(data.error);
    })
    .fail(function (jqXHR, textStatus, errorThrown) {
      alert(textStatus + ': ' + errorThrown);
    })
    .always(function (data) {
      console.log(data);
    });
}

function get_graph_products() {
  $.ajax({
    url: window.location.pathname,
    type: 'POST',
    data: {
      action: 'get_graph_products',
    },
    dataType: 'json',
  })
    .done(function (data) {
      if (!data.hasOwnProperty('error')) {
        graphpie.addSeries(data);
        return false;
      }
      message_error(data.error);
    })
    .fail(function (jqXHR, textStatus, errorThrown) {
      alert(textStatus + ': ' + errorThrown);
    })
    .always(function (data) {});
}

$(function () {
  get_graph_sales();
  get_graph_products();
});

function alertSweet() {
  const Toast = Swal.mixin({
    toast: true,
    position: 'top-end',
    showConfirmButton: false,
    timer: 1000,
    timerProgressBar: true,
    didOpen: (toast) => {
      toast.addEventListener('mouseenter', Swal.stopTimer);
      toast.addEventListener('mouseleave', Swal.resumeTimer);
    },
  });

  Toast.fire({
    icon: 'success',
    title: 'Precios actualizados!',
  });
}

function up_dolar() {
  var dolar = document.getElementById('dolar').value;
  dolar = dolar.replace(',', '.');
  
  var parameters = new FormData();
  parameters.append('dolar', dolar);
  // NUEVO (multisede): no se envía 'sede' — el backend decide el alcance
  // según quién hace el cambio: un superusuario actualiza la tasa GLOBAL
  // (todas las sedes); un Gestor, solo la de su sede activa (la resuelve
  // el backend con resolve_write_sede_id, usando la sesión).
  parameters.append('action', 'upDolar');
  $.ajax({
    url: window.location.pathname,
    type: 'POST',
    data: parameters,
    dataType: 'json',
    processData: false,
    contentType: false,
  })
    .done(function (data) {
      if (!data.hasOwnProperty('error')) {
        alertSweet();
        window.setTimeout(function () {
          window.location.reload();
        }, 1500);
      } else {
        console.log('data');
        alert('Ocurrió un error');
      }
    })
    .fail(function (jqXHR, textStatus, errorThrown) {
      alert(textStatus + ': ' + errorThrown);
    })
    .always(function (data) {});
}
